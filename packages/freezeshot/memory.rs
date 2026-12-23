//! The memory a frame is captured into.
//!
//! Best is memory the GPU writes to and shows from by itself: then a frame is never copied through the CPU, which takes
//! the compositor tens of milliseconds for a 4K screen, twice. udmabuf makes such a buffer out of plain memory, with no
//! graphics driver to load, and the picture is read from it like from a file.

use std::{
    error::Error,
    ffi::c_void,
    fs::File,
    os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd},
};

use rustix::{
    fs::{MemfdFlags, SealFlags, fcntl_add_seals, memfd_create},
    io,
    ioctl::{self, Ioctl, IoctlOutput, Opcode, opcode},
};

use crate::geometry::Size;

pub const BYTES_PER_PIXEL: i32 = 4;

/// What GPUs want a line to be a multiple of: 256 bytes for AMD, 64 for Intel
const GPU_ALIGNMENT: i32 = 256;
const PAGE: u64 = 4096;

pub struct Memory {
    pub file: File,
    pub stride: i32,
    /// The same memory for the GPU
    pub dmabuf: Option<OwnedFd>,
}

impl Memory {
    pub fn new(size: Size) -> Result<Self, Box<dyn Error>> {
        let stride = size.0 * BYTES_PER_PIXEL;
        let file = File::from(memfd_create("freezeshot", MemfdFlags::CLOEXEC)?);
        file.set_len(u64::try_from(stride * size.1)?)?;
        Ok(Self {
            file,
            stride,
            dmabuf: None,
        })
    }

    pub fn for_gpu(size: Size) -> Result<Self, Box<dyn Error>> {
        let stride = (size.0 * BYTES_PER_PIXEL + GPU_ALIGNMENT - 1) / GPU_ALIGNMENT * GPU_ALIGNMENT;
        let bytes = u64::try_from(stride * size.1)?.next_multiple_of(PAGE);
        let file = File::from(memfd_create(
            "freezeshot",
            MemfdFlags::CLOEXEC | MemfdFlags::ALLOW_SEALING,
        )?);
        file.set_len(bytes)?;
        fcntl_add_seals(&file, SealFlags::SHRINK)?;

        let device = File::options().read(true).write(true).open("/dev/udmabuf")?;
        let request = Create(UdmabufCreate {
            memfd: u32::try_from(file.as_raw_fd())?,
            flags: UDMABUF_FLAGS_CLOEXEC,
            offset: 0,
            size: bytes,
        });
        // SAFETY: `Create` is UDMABUF_CREATE as linux/udmabuf.h has it, and the device is udmabuf's
        #[allow(unsafe_code)]
        let dmabuf = unsafe { ioctl::ioctl(&device, request) }?;
        Ok(Self {
            file,
            stride,
            dmabuf: Some(dmabuf),
        })
    }

    /// Waits until the GPU is done writing, so the file has the whole frame
    pub fn settle(&self) -> Result<(), Box<dyn Error>> {
        const DMA_BUF_SYNC_READ: u64 = 1;
        if let Some(dmabuf) = &self.dmabuf {
            // SAFETY: DMA_BUF_IOCTL_SYNC takes a struct dma_buf_sync, which is one u64, and only reads it
            #[allow(unsafe_code)]
            unsafe {
                let request = ioctl::Setter::<{ opcode::write::<u64>(b'b', 0) }, u64>::new(DMA_BUF_SYNC_READ);
                ioctl::ioctl(dmabuf, request)?;
            }
        }
        Ok(())
    }
}

const UDMABUF_FLAGS_CLOEXEC: u32 = 1;

/// `struct udmabuf_create`
#[repr(C)]
struct UdmabufCreate {
    memfd: u32,
    flags: u32,
    offset: u64,
    size: u64,
}

struct Create(UdmabufCreate);

// SAFETY: the opcode, the struct and the file descriptor it returns are those of linux/udmabuf.h. The kernel only reads
// the struct
#[allow(unsafe_code)]
unsafe impl Ioctl for Create {
    type Output = OwnedFd;

    const IS_MUTATING: bool = false;

    fn opcode(&self) -> Opcode {
        opcode::write::<UdmabufCreate>(b'u', 0x42)
    }

    fn as_ptr(&mut self) -> *mut c_void {
        (&raw mut self.0).cast()
    }

    unsafe fn output_from_ptr(out: IoctlOutput, _: *mut c_void) -> io::Result<Self::Output> {
        // SAFETY: the ioctl succeeded, so this is a new file descriptor that nobody else has
        Ok(unsafe { OwnedFd::from_raw_fd(RawFd::from(out)) })
    }
}
