//! The frozen screen with the selection on it.
//!
//! Each screen gets a layer surface with its captured frame, and the film and the outline over it are subsurfaces of
//! one pixel that the compositor scales, so dragging never touches the frame. The windows and the captures are asked
//! for at once.
//!
//! What takes long is memory: the kernel clears it, and the GPU maps it when it first writes there. So a frame's memory
//! is kept for the next one, and `warm` gets it ready ahead of the first.

use std::{
    error::Error,
    io::ErrorKind,
    os::{
        fd::{AsFd, BorrowedFd},
        unix::fs::FileExt,
    },
    thread,
    time::{Duration, Instant},
};

use rustix::{
    event::{PollFd, PollFlags, Timespec, poll},
    io::Errno,
};
use wayland_client::{
    Connection, Dispatch, EventQueue, Proxy, QueueHandle, WEnum,
    backend::WaylandError,
    delegate_noop, event_created_child,
    globals::{GlobalList, GlobalListContents, registry_queue_init},
    protocol::{
        wl_buffer::WlBuffer,
        wl_callback::{self, WlCallback},
        wl_compositor::WlCompositor,
        wl_keyboard::{self, KeyState, WlKeyboard},
        wl_output::{self, Transform, WlOutput},
        wl_pointer::{self, ButtonState, WlPointer},
        wl_region::WlRegion,
        wl_registry::{self, WlRegistry},
        wl_seat::{self, Capability, WlSeat},
        wl_shm::{Format, WlShm},
        wl_shm_pool::WlShmPool,
        wl_subcompositor::WlSubcompositor,
        wl_subsurface::WlSubsurface,
        wl_surface::WlSurface,
    },
};
use wayland_protocols::{
    ext::{
        image_capture_source::v1::client::{
            ext_image_capture_source_v1::ExtImageCaptureSourceV1,
            ext_output_image_capture_source_manager_v1::ExtOutputImageCaptureSourceManagerV1,
        },
        image_copy_capture::v1::client::{
            ext_image_copy_capture_frame_v1::{self, ExtImageCopyCaptureFrameV1},
            ext_image_copy_capture_manager_v1::{ExtImageCopyCaptureManagerV1, Options},
            ext_image_copy_capture_session_v1::{self, ExtImageCopyCaptureSessionV1},
        },
    },
    wp::{
        cursor_shape::v1::client::{
            wp_cursor_shape_device_v1::{Shape, WpCursorShapeDeviceV1},
            wp_cursor_shape_manager_v1::WpCursorShapeManagerV1,
        },
        linux_dmabuf::zv1::client::{
            zwp_linux_buffer_params_v1::{self, Flags, ZwpLinuxBufferParamsV1},
            zwp_linux_dmabuf_v1::ZwpLinuxDmabufV1,
        },
        single_pixel_buffer::v1::client::wp_single_pixel_buffer_manager_v1::WpSinglePixelBufferManagerV1,
        viewporter::client::{wp_viewport::WpViewport, wp_viewporter::WpViewporter},
    },
};
use wayland_protocols_wlr::layer_shell::v1::client::{
    zwlr_layer_shell_v1::{Layer, ZwlrLayerShellV1},
    zwlr_layer_surface_v1::{self, Anchor, KeyboardInteractivity, ZwlrLayerSurfaceV1},
};

use crate::{
    frame::{FORMATS, Frame},
    geometry::{Point, Rect, Scale, Size, upright},
    label::{self, LabelFont},
    memory::Memory,
};

/// White at a quarter, premultiplied
const FILM: u32 = 0x4040_4040;
const OUTLINE_WIDTH: i32 = 2;
const LABEL_HEIGHT: i32 = 24;
const LABEL_GAP: i32 = 8;
/// Showing the screens takes milliseconds. A compositor that doesn't by then won't
const PATIENCE: Duration = Duration::from_secs(3);
/// How long the other screens wait for one that has no frame, as when it is off
const GRACE: Duration = Duration::from_millis(50);

/// evdev's codes, the ones the compositor sends whatever the layout
const KEY_ESC: u32 = 1;
const KEY_LEFTSHIFT: u32 = 42;
const KEY_RIGHTSHIFT: u32 = 54;
const KEY_SPACE: u32 = 57;
const BTN_LEFT: u32 = 0x110;

struct Globals {
    compositor: WlCompositor,
    subcompositor: WlSubcompositor,
    shm: WlShm,
    dmabuf: Option<ZwpLinuxDmabufV1>,
    viewporter: WpViewporter,
    cursor_shapes: WpCursorShapeManagerV1,
    shell: ZwlrLayerShellV1,
    sources: ExtOutputImageCaptureSourceManagerV1,
    captures: ExtImageCopyCaptureManagerV1,
    film: WlBuffer,
    black: WlBuffer,
    nothing: WlBuffer,
    nowhere: WlRegion,
}

/// A piece of the overlay: a surface that lets the pointer through
struct Piece {
    surface: WlSurface,
    subsurface: WlSubsurface,
    viewport: WpViewport,
}

impl Piece {
    fn new(globals: &Globals, parent: &WlSurface, qh: &QueueHandle<Overlay>) -> Self {
        let surface = globals.compositor.create_surface(qh, ());
        surface.set_input_region(Some(&globals.nowhere));
        Self {
            subsurface: globals.subcompositor.get_subsurface(&surface, parent, qh, ()),
            viewport: globals.viewporter.get_viewport(&surface, qh, ()),
            surface,
        }
    }

    /// Shows with the parent's next commit
    fn place(&self, buffer: &WlBuffer, rect: Rect) {
        if rect.is_empty() {
            self.surface.attach(None, 0, 0);
        } else {
            self.subsurface.set_position(rect.x, rect.y);
            self.viewport.set_destination(rect.width, rect.height);
            self.surface.attach(Some(buffer), 0, 0);
            self.surface.damage_buffer(0, 0, i32::MAX, i32::MAX);
        }
        self.surface.commit();
    }

    fn hide(&self) {
        self.surface.attach(None, 0, 0);
        self.surface.commit();
    }
}

struct Label {
    text: String,
    size: Size,
    buffer: WlBuffer,
}

/// What the screen is shown in
struct Window {
    surface: WlSurface,
    layer: ZwlrLayerSurfaceV1,
    viewport: WpViewport,
    logical: Option<Size>,
    /// The film, the outline and the label, once the screen is shown
    pieces: Option<([Piece; 4], [Piece; 4], Piece)>,
    label: Option<Label>,
    /// The compositor hasn't shown the last change yet
    drawing: bool,
    dirty: bool,
    nudge: Nudge,
}

/// An invisible window under all others that opens after the screen is shown. sway looks at what is under the pointer
/// when a window opens, but before it has its picture, so only the next one makes it notice the last. Without this, a
/// press would miss the screen until the pointer has moved
struct Nudge {
    surface: WlSurface,
    layer: ZwlrLayerSurfaceV1,
    configured: bool,
    done: bool,
}

struct NudgeOf(usize);

/// An output whose changes make the spare memory useless
struct Watched;

struct Screen {
    /// Never used again, so late answers of the compositor find nothing
    id: usize,
    session: ExtImageCopyCaptureSessionV1,
    pixels: Size,
    format: Option<Format>,
    /// What the GPU can write in lines, if anything
    gpu_format: Option<Format>,
    transform: Transform,
    /// The compositor has said what it needs of a buffer
    asked: bool,
    memory: Option<Memory>,
    buffer: Option<WlBuffer>,
    captured: bool,
    gone: bool,
    /// None if the capture is only there to get the memory ready
    window: Option<Window>,
}

/// Memory that has been written to, with the compositor's buffer for it
struct Spare {
    pixels: Size,
    format: Format,
    memory: Memory,
    buffer: WlBuffer,
}

struct Drag {
    screen: usize,
    anchor: Point,
}

enum Outcome {
    Cancelled,
    Selected(usize, Option<Rect>),
}

struct Overlay {
    globals: Globals,
    screens: Vec<Screen>,
    spares: Vec<Spare>,
    next_id: usize,
    pointer: Option<WlPointer>,
    keyboard: Option<WlKeyboard>,
    hovered: Option<usize>,
    position: Point,
    drag: Option<Drag>,
    moving: bool,
    square: bool,
    font: Option<LabelFont>,
    outcome: Option<Outcome>,
    /// When the screens may be shown without the ones that have no frame yet
    deadline: Option<Instant>,
    /// Since when the spare memory may not fit the screens
    changed: Option<Instant>,
}

pub struct Freezer {
    connection: Connection,
    list: GlobalList,
    queue: EventQueue<Overlay>,
    overlay: Overlay,
}

impl Freezer {
    pub fn new() -> Result<Self, Box<dyn Error>> {
        let connection = Connection::connect_to_env()?;
        let (list, queue) = registry_queue_init::<Overlay>(&connection)?;
        let overlay = Overlay::new(&list, &queue.handle())?;
        Ok(Self {
            connection,
            list,
            queue,
            overlay,
        })
    }

    fn outputs(&self) -> Vec<u32> {
        self.list.contents().with_list(|globals| {
            globals
                .iter()
                .filter(|global| global.interface == WlOutput::interface().name)
                .map(|global| global.name)
                .collect()
        })
    }

    /// Gets the memory for the screens of now ready, by capturing them for nobody
    pub fn warm(&mut self) {
        let qh = self.queue.handle();
        self.overlay.clear();
        for spare in self.overlay.spares.drain(..) {
            spare.buffer.destroy();
        }
        self.overlay.changed = None;
        if self.overlay.font.is_none() {
            self.overlay.font = Some(LabelFont::load());
        }
        for name in self.outputs() {
            let output: WlOutput = self.list.registry().bind(name, 1, &qh, ());
            self.overlay.add_screen(&output, false, &qh);
        }
    }

    /// Tells when the screens change, from now on
    pub fn watch(&mut self) {
        for name in self.outputs() {
            let _: WlOutput = self.list.registry().bind(name, 2, &self.queue.handle(), Watched);
        }
    }

    /// How long until `warm` is due: a while after the last change of the screens, as one rarely comes alone
    pub fn stale_in(&self) -> Option<Duration> {
        let changed = self.overlay.changed?;
        Some(Duration::from_secs(1).saturating_sub(changed.elapsed()))
    }

    /// Handles what the compositor sends, until there is something from `other` or the time is over
    pub fn wait(&mut self, other: Option<BorrowedFd>, timeout: Option<Duration>) -> Result<bool, Box<dyn Error>> {
        let qh = self.queue.handle();
        if self.queue.dispatch_pending(&mut self.overlay)? > 0 {
            self.overlay.capture(&qh)?;
            self.queue.flush()?;
            return Ok(false);
        }
        self.queue.flush()?;
        let Some(guard) = self.queue.prepare_read() else {
            return Ok(false);
        };
        let timeout = timeout.map(Timespec::try_from).transpose()?;
        let mut waiting = vec![PollFd::new(&self.connection, PollFlags::IN)];
        waiting.extend(other.map(|fd| PollFd::from_borrowed_fd(fd, PollFlags::IN)));
        match poll(&mut waiting, timeout.as_ref()) {
            Ok(_) | Err(Errno::INTR) => {}
            Err(error) => return Err(error.into()),
        }
        let mut ready = waiting.iter().map(|fd| !fd.revents().is_empty());
        let (compositor, other) = (ready.next() == Some(true), ready.next() == Some(true));
        drop(ready);
        if compositor {
            match guard.read() {
                // Another part of a message is still to come
                Err(WaylandError::Io(error)) if error.kind() == ErrorKind::WouldBlock => {}
                read => drop(read?),
            }
            self.queue.dispatch_pending(&mut self.overlay)?;
            self.overlay.capture(&qh)?;
            self.queue.flush()?;
        } else {
            drop(guard);
        }
        Ok(other)
    }

    /// Freezes the screens, lets the user select, and makes the picture. Nothing if they changed their mind
    pub fn screenshot(&mut self) -> Result<Option<Vec<u8>>, Box<dyn Error>> {
        let result = self.select();
        // The screens are live again before the picture is made
        self.overlay.close();
        self.queue.roundtrip(&mut self.overlay)?;
        let picture = match result {
            Ok(Outcome::Selected(id, selection)) => self.overlay.picture(id, selection).map(Some),
            Ok(Outcome::Cancelled) => Ok(None),
            Err(error) => Err(error),
        };
        self.overlay.clear();
        self.queue.flush()?;
        picture
    }

    fn select(&mut self) -> Result<Outcome, Box<dyn Error>> {
        let qh = self.queue.handle();
        self.overlay.clear();
        self.overlay.outcome = None;
        self.overlay.deadline = None;
        for name in self.outputs() {
            let output: WlOutput = self.list.registry().bind(name, 1, &qh, ());
            self.overlay.add_screen(&output, true, &qh);
        }
        if self.overlay.screens.is_empty() {
            return Err("there are no screens".into());
        }

        let start = Instant::now();
        loop {
            let timeout = if self.overlay.is_shown() {
                None
            } else if start.elapsed() > PATIENCE {
                return Err("the compositor shows no frozen screen".into());
            } else {
                Some(Duration::from_millis(10))
            };
            self.wait(None, timeout)?;
            self.overlay.show(&qh);
            self.overlay.redraw(&qh)?;
            if let Some(outcome) = self.overlay.outcome.take() {
                return Ok(outcome);
            }
        }
    }
}

fn shared(shm: &WlShm, memory: &Memory, size: Size, format: Format, qh: &QueueHandle<Overlay>) -> WlBuffer {
    let pool = shm.create_pool(memory.file.as_fd(), memory.stride * size.1, qh, ());
    let buffer = pool.create_buffer(0, size.0, size.1, memory.stride, format, qh, ());
    pool.destroy();
    buffer
}

/// DRM's name of a format. The two oldest have other numbers in `wl_shm`
fn fourcc(format: Format) -> u32 {
    match format {
        Format::Argb8888 => u32::from_le_bytes(*b"AR24"),
        Format::Xrgb8888 => u32::from_le_bytes(*b"XR24"),
        other => other.into(),
    }
}

/// The better one of the formats the picture can be read from
fn better(known: Option<Format>, offered: Format) -> Option<Format> {
    let rank = |format| FORMATS.iter().position(|f| *f == format);
    match (known.and_then(rank), rank(offered)) {
        (Some(old), Some(new)) if new < old => Some(offered),
        (None, Some(_)) => Some(offered),
        _ => known,
    }
}

impl Window {
    fn new(globals: &Globals, output: &WlOutput, id: usize, qh: &QueueHandle<Overlay>) -> Self {
        let surface = globals.compositor.create_surface(qh, ());
        let viewport = globals.viewporter.get_viewport(&surface, qh, ());
        let layer =
            globals
                .shell
                .get_layer_surface(&surface, Some(output), Layer::Overlay, "freezeshot".into(), qh, id);
        layer.set_anchor(Anchor::all());
        layer.set_exclusive_zone(-1);
        layer.set_keyboard_interactivity(KeyboardInteractivity::Exclusive);
        surface.commit();

        let nudge = globals.compositor.create_surface(qh, ());
        nudge.set_input_region(Some(&globals.nowhere));
        let nudge_layer = globals.shell.get_layer_surface(
            &nudge,
            Some(output),
            Layer::Bottom,
            "freezeshot-nudge".into(),
            qh,
            NudgeOf(id),
        );
        nudge_layer.set_size(1, 1);
        nudge_layer.set_exclusive_zone(-1);
        nudge.commit();
        Self {
            surface,
            layer,
            viewport,
            logical: None,
            pieces: None,
            label: None,
            drawing: false,
            dirty: false,
            nudge: Nudge {
                surface: nudge,
                layer: nudge_layer,
                configured: false,
                done: false,
            },
        }
    }

    fn close(&self) {
        self.nudge.layer.destroy();
        self.nudge.surface.destroy();
        self.layer.destroy();
        if let Some((film, outline, label)) = &self.pieces {
            for piece in film.iter().chain(outline).chain([label]) {
                piece.viewport.destroy();
                piece.subsurface.destroy();
                piece.surface.destroy();
            }
        }
        if let Some(label) = &self.label {
            label.buffer.destroy();
        }
        self.viewport.destroy();
        self.surface.destroy();
    }

    /// The film over all but the selection, its outline and its size
    fn draw(
        &mut self,
        id: usize,
        logical: Size,
        scale: Scale,
        selection: Option<Rect>,
        font: Option<&LabelFont>,
        globals: &Globals,
        qh: &QueueHandle<Overlay>,
    ) -> Result<(), Box<dyn Error>> {
        let Some((film, outline, label)) = &self.pieces else {
            return Ok(());
        };
        if let Some(rect) = selection {
            for (piece, rect) in film.iter().zip(rect.around(logical)) {
                piece.place(&globals.film, rect);
            }
            for (piece, rect) in outline.iter().zip(rect.outline(OUTLINE_WIDTH, logical)) {
                piece.place(&globals.black, rect);
            }
            if let Some(font) = font.and_then(LabelFont::get) {
                let pixels = scale.pixels(rect);
                let text = format!("{} × {}", pixels.width, pixels.height);
                if self.label.as_ref().is_none_or(|label| label.text != text) {
                    let (size, image) = label::draw(font, &text, scale.apply(LABEL_HEIGHT));
                    let memory = Memory::new(size)?;
                    memory.file.write_all_at(&image, 0)?;
                    let buffer = shared(&globals.shm, &memory, size, Format::Argb8888, qh);
                    if let Some(old) = self.label.replace(Label { text, size, buffer }) {
                        old.buffer.destroy();
                    }
                }
                if let Some(Label { size, buffer, .. }) = &self.label {
                    let width = LABEL_HEIGHT * size.0 / size.1.max(1);
                    label.place(buffer, label_place(rect, (width, LABEL_HEIGHT), logical));
                }
            }
        } else {
            let [all, rest @ ..] = film;
            all.place(&globals.film, Rect::whole(logical));
            for piece in rest.iter().chain(outline).chain([label]) {
                piece.hide();
            }
        }
        self.surface.frame(qh, id);
        self.surface.commit();
        self.drawing = true;
        self.dirty = false;
        Ok(())
    }
}

/// Below the selection's right corner, or inside it where there is no room
fn label_place(selection: Rect, label: Size, screen: Size) -> Rect {
    let below = selection.y + selection.height + LABEL_GAP;
    let y = if below + label.1 <= screen.1 {
        below
    } else {
        (selection.y + selection.height - LABEL_GAP).min(screen.1) - label.1
    };
    Rect {
        x: (selection.x + selection.width - label.0).max(0),
        y: y.max(0),
        width: label.0,
        height: label.1,
    }
}

impl Screen {
    fn scale(&self) -> Option<Scale> {
        let logical = self.window.as_ref()?.logical?;
        Some(Scale::new(logical, upright(self.pixels, self.transform)))
    }

    /// Asks for the frame, into the buffer
    fn capture(&mut self, buffer: WlBuffer, qh: &QueueHandle<Overlay>) {
        let frame = self.session.create_frame(qh, self.id);
        frame.attach_buffer(&buffer);
        frame.damage_buffer(0, 0, self.pixels.0, self.pixels.1);
        frame.capture();
        self.buffer = Some(buffer);
    }

    /// Through the CPU, which every compositor can do
    fn capture_shared(&mut self, shm: &WlShm, qh: &QueueHandle<Overlay>) -> Result<(), Box<dyn Error>> {
        self.gpu_format = None;
        let memory = Memory::new(self.pixels)?;
        let format = self.format.ok_or("the compositor offers no format I know")?;
        let buffer = shared(shm, &memory, self.pixels, format, qh);
        self.memory = Some(memory);
        self.capture(buffer, qh);
        Ok(())
    }

    fn show(&mut self, globals: &Globals, qh: &QueueHandle<Overlay>) {
        let (Some(scale), Some(buffer)) = (self.scale(), &self.buffer) else {
            return;
        };
        let Some(window) = self.window.as_mut().filter(|window| window.pieces.is_none()) else {
            return;
        };
        let Some(logical) = window.logical.filter(|_| self.captured) else {
            return;
        };
        let shown = scale.shown();
        window.surface.set_buffer_transform(self.transform);
        window
            .viewport
            .set_source(0.0, 0.0, f64::from(shown.0), f64::from(shown.1));
        window.viewport.set_destination(logical.0, logical.1);
        window.surface.attach(Some(buffer), 0, 0);
        window.surface.damage_buffer(0, 0, i32::MAX, i32::MAX);
        let piece = || Piece::new(globals, &window.surface, qh);
        window.pieces = Some((
            [piece(), piece(), piece(), piece()],
            [piece(), piece(), piece(), piece()],
            piece(),
        ));
        window.dirty = true;
    }
}

impl Overlay {
    fn new(list: &GlobalList, qh: &QueueHandle<Self>) -> Result<Self, Box<dyn Error>> {
        let compositor: WlCompositor = list.bind(qh, 4..=6, ())?;
        let pixels: WpSinglePixelBufferManagerV1 = list.bind(qh, 1..=1, ())?;
        let globals = Globals {
            subcompositor: list.bind(qh, 1..=1, ())?,
            shm: list.bind(qh, 1..=1, ())?,
            dmabuf: list.bind(qh, 2..=3, ()).ok(),
            viewporter: list.bind(qh, 1..=1, ())?,
            cursor_shapes: list.bind(qh, 1..=1, ())?,
            shell: list.bind(qh, 1..=4, ())?,
            sources: list.bind(qh, 1..=1, ())?,
            captures: list.bind(qh, 1..=1, ())?,
            film: pixels.create_u32_rgba_buffer(FILM, FILM, FILM, FILM, qh, ()),
            black: pixels.create_u32_rgba_buffer(0, 0, 0, u32::MAX, qh, ()),
            nothing: pixels.create_u32_rgba_buffer(0, 0, 0, 0, qh, ()),
            nowhere: compositor.create_region(qh, ()),
            compositor,
        };
        let _: WlSeat = list.bind(qh, 1..=5, ())?;
        Ok(Self {
            globals,
            screens: Vec::new(),
            spares: Vec::new(),
            next_id: 0,
            pointer: None,
            keyboard: None,
            hovered: None,
            position: (0, 0),
            drag: None,
            moving: false,
            square: false,
            font: None,
            outcome: None,
            deadline: None,
            changed: None,
        })
    }

    fn add_screen(&mut self, output: &WlOutput, shown: bool, qh: &QueueHandle<Self>) {
        let id = self.next_id;
        self.next_id += 1;
        let source = self.globals.sources.create_source(output, qh, ());
        let session = self.globals.captures.create_session(&source, Options::empty(), qh, id);
        source.destroy();
        self.screens.push(Screen {
            id,
            session,
            pixels: (0, 0),
            format: None,
            gpu_format: None,
            transform: Transform::Normal,
            asked: false,
            memory: None,
            buffer: None,
            captured: false,
            gone: false,
            window: shown.then(|| Window::new(&self.globals, output, id, qh)),
        });
    }

    fn screen(&mut self, id: usize) -> Option<&mut Screen> {
        self.screens.iter_mut().find(|screen| screen.id == id)
    }

    /// Takes the windows away
    fn close(&mut self) {
        for window in self.screens.iter().filter_map(|screen| screen.window.as_ref()) {
            window.close();
        }
        self.drag = None;
        self.hovered = None;
        self.moving = false;
        self.square = false;
    }

    /// Forgets the screens, and keeps their memory
    fn clear(&mut self) {
        for screen in self.screens.drain(..) {
            screen.session.destroy();
            match (screen.memory, screen.buffer, screen.gpu_format) {
                (Some(memory), Some(buffer), Some(format)) if screen.captured => self.spares.push(Spare {
                    pixels: screen.pixels,
                    format,
                    memory,
                    buffer,
                }),
                (_, Some(buffer), _) => buffer.destroy(),
                _ => {}
            }
        }
    }

    fn picture(&mut self, id: usize, selection: Option<Rect>) -> Result<Vec<u8>, Box<dyn Error>> {
        let screen = self.screen(id).ok_or("no such screen")?;
        let scale = screen.scale().ok_or("the screen has no size")?;
        let frame = Frame {
            memory: screen.memory.as_ref().ok_or("the screen has no frame")?,
            size: screen.pixels,
            format: screen.gpu_format.or(screen.format).ok_or("the frame has no format")?,
            transform: screen.transform,
        };
        frame.png(selection.map_or_else(|| Rect::whole(frame.upright()), |rect| scale.pixels(rect)))
    }

    /// Asks for the frames of the screens whose needs are known by now
    fn capture(&mut self, qh: &QueueHandle<Self>) -> Result<(), Box<dyn Error>> {
        let globals = &self.globals;
        let spares = &mut self.spares;
        let mut asked = Vec::new();
        for screen in &mut self.screens {
            if !screen.asked || screen.memory.is_some() || screen.gone {
                continue;
            }
            let spare = spares
                .iter()
                .position(|spare| spare.pixels == screen.pixels && Some(spare.format) == screen.gpu_format);
            if let Some(index) = spare {
                let spare = spares.swap_remove(index);
                screen.memory = Some(spare.memory);
                screen.capture(spare.buffer, qh);
            } else {
                asked.push(screen);
            }
        }

        // The kernel clears the memory first, milliseconds for each screen, so all at once
        thread::scope(|scope| {
            for screen in &mut asked {
                if globals.dmabuf.is_some() && screen.gpu_format.is_some() {
                    scope.spawn(|| screen.memory = Memory::for_gpu(screen.pixels).ok());
                }
            }
        });

        for screen in asked {
            let gpu = screen.memory.as_ref().and_then(|memory| {
                Some((
                    globals.dmabuf.as_ref()?,
                    memory.dmabuf.as_ref()?,
                    memory.stride,
                    screen.gpu_format?,
                ))
            });
            if let Some((dmabuf, fd, stride, format)) = gpu {
                let params = dmabuf.create_params(qh, screen.id);
                params.add(fd.as_fd(), 0, 0, u32::try_from(stride)?, 0, 0);
                params.create(screen.pixels.0, screen.pixels.1, fourcc(format), Flags::empty());
            } else {
                screen.capture_shared(&globals.shm, qh)?;
            }
        }
        Ok(())
    }

    /// The GPU doesn't take the buffer
    fn without_gpu(&mut self, id: usize, qh: &QueueHandle<Self>) {
        let shm = self.globals.shm.clone();
        let captured = self.screen(id).map(|screen| screen.capture_shared(&shm, qh));
        if matches!(captured, Some(Err(_))) {
            self.lost(id);
        }
    }

    fn is_shown(&self) -> bool {
        self.screens
            .iter()
            .filter(|screen| !screen.gone)
            .all(|screen| screen.window.as_ref().is_some_and(|window| window.pieces.is_some()))
    }

    /// Shows the screens once all have their frames: the first one to show takes the focus, and a menu on another
    /// would close before it is captured
    fn show(&mut self, qh: &QueueHandle<Self>) {
        let mut screens = self.screens.iter().filter(|screen| !screen.gone);
        let late = self.deadline.is_some_and(|deadline| Instant::now() >= deadline);
        if late || screens.all(|screen| screen.captured) {
            for screen in &mut self.screens {
                screen.show(&self.globals, qh);
            }
        }
    }

    /// What is selected on a screen now
    fn selection(&self, id: usize) -> Option<Rect> {
        let drag = self.drag.as_ref().filter(|drag| drag.screen == id)?;
        let rect = Rect::between(drag.anchor, self.position, self.square, self.logical(id)?);
        (!rect.is_click()).then_some(rect)
    }

    fn logical(&self, id: usize) -> Option<Size> {
        let screen = self.screens.iter().find(|screen| screen.id == id)?;
        screen.window.as_ref()?.logical
    }

    /// Once per frame of the compositor, however often the pointer moves
    fn redraw(&mut self, qh: &QueueHandle<Self>) -> Result<(), Box<dyn Error>> {
        for index in 0..self.screens.len() {
            let Some(id) = self.screens.get(index).map(|screen| screen.id) else {
                continue;
            };
            let selection = self.selection(id);
            let Some(screen) = self.screens.get_mut(index).filter(|screen| !screen.gone) else {
                continue;
            };
            let (Some(scale), Some(window)) = (screen.scale(), &mut screen.window) else {
                continue;
            };
            let Some(logical) = window.logical else {
                continue;
            };
            if window.dirty && !window.drawing {
                window.draw(id, logical, scale, selection, self.font.as_ref(), &self.globals, qh)?;
            }
            let nudge = &mut window.nudge;
            if window.pieces.is_some() && nudge.configured && !nudge.done {
                nudge.surface.attach(Some(&self.globals.nothing), 0, 0);
                nudge.surface.commit();
                nudge.done = true;
            }
        }
        Ok(())
    }

    fn mark_dirty(&mut self) {
        let window = self
            .drag
            .as_ref()
            .map(|drag| drag.screen)
            .and_then(|id| self.screen(id)?.window.as_mut());
        if let Some(window) = window {
            window.dirty = true;
        }
    }

    /// A drag stays on the screen it began on, so its edges are easy to hit
    #[allow(clippy::cast_possible_truncation)]
    fn moved(&mut self, x: f64, y: f64) {
        let on = self.drag.as_ref().map(|drag| drag.screen).or(self.hovered);
        let Some(size) = on.and_then(|id| self.logical(id)) else {
            return;
        };
        let to = (
            (x.floor() as i32).clamp(0, size.0 - 1),
            (y.floor() as i32).clamp(0, size.1 - 1),
        );
        if self.moving
            && let Some(drag) = &mut self.drag
        {
            let by = (to.0 - self.position.0, to.1 - self.position.1);
            drag.anchor = (
                (drag.anchor.0 + by.0).clamp(0, size.0 - 1),
                (drag.anchor.1 + by.1).clamp(0, size.1 - 1),
            );
        }
        self.position = to;
        self.mark_dirty();
    }

    fn released(&mut self) {
        let Some(screen) = self.drag.as_ref().map(|drag| drag.screen) else {
            return;
        };
        self.outcome = Some(Outcome::Selected(screen, self.selection(screen)));
    }

    /// The compositor took a screen away: unplugged, for example
    fn lost(&mut self, id: usize) {
        if let Some(screen) = self.screen(id) {
            screen.gone = true;
        }
        if self.screens.iter().all(|screen| screen.gone) || self.drag.as_ref().is_some_and(|d| d.screen == id) {
            self.outcome = Some(Outcome::Cancelled);
        }
    }
}

impl Dispatch<ZwlrLayerSurfaceV1, usize> for Overlay {
    fn event(
        state: &mut Self,
        layer: &ZwlrLayerSurfaceV1,
        event: zwlr_layer_surface_v1::Event,
        &id: &usize,
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        match event {
            zwlr_layer_surface_v1::Event::Configure { serial, width, height } => {
                let Some(window) = state.screen(id).and_then(|screen| screen.window.as_mut()) else {
                    return;
                };
                layer.ack_configure(serial);
                let (Ok(width), Ok(height)) = (i32::try_from(width), i32::try_from(height)) else {
                    return;
                };
                if window.pieces.is_some() && window.logical != Some((width, height)) {
                    // The screen has another size now, what is on it doesn't fit
                    state.outcome = Some(Outcome::Cancelled);
                    return;
                }
                window.logical = Some((width, height));
            }
            zwlr_layer_surface_v1::Event::Closed => state.lost(id),
            _ => {}
        }
    }
}

impl Dispatch<ZwlrLayerSurfaceV1, NudgeOf> for Overlay {
    fn event(
        state: &mut Self,
        layer: &ZwlrLayerSurfaceV1,
        event: zwlr_layer_surface_v1::Event,
        &NudgeOf(id): &NudgeOf,
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        if let zwlr_layer_surface_v1::Event::Configure { serial, .. } = event
            && let Some(window) = state.screen(id).and_then(|screen| screen.window.as_mut())
        {
            layer.ack_configure(serial);
            window.nudge.configured = true;
        }
    }
}

impl Dispatch<ExtImageCopyCaptureSessionV1, usize> for Overlay {
    fn event(
        state: &mut Self,
        _: &ExtImageCopyCaptureSessionV1,
        event: ext_image_copy_capture_session_v1::Event,
        &id: &usize,
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        use ext_image_copy_capture_session_v1::Event;
        let Some(screen) = state.screen(id) else {
            return;
        };
        match event {
            Event::BufferSize { width, height } if !screen.asked => {
                if let (Ok(width), Ok(height)) = (i32::try_from(width), i32::try_from(height)) {
                    screen.pixels = (width, height);
                }
            }
            Event::ShmFormat {
                format: WEnum::Value(format),
            } if !screen.asked => screen.format = better(screen.format, format),
            Event::DmabufFormat { format, modifiers } if !screen.asked => {
                let linear = modifiers.as_chunks::<8>().0.contains(&[0; 8]);
                let format = FORMATS.into_iter().find(|known| fourcc(*known) == format);
                if let (true, Some(format)) = (linear, format) {
                    screen.gpu_format = better(screen.gpu_format, format);
                }
            }
            Event::Done => screen.asked = true,
            Event::Stopped if !screen.captured => state.lost(id),
            _ => {}
        }
    }
}

impl Dispatch<ExtImageCopyCaptureFrameV1, usize> for Overlay {
    fn event(
        state: &mut Self,
        frame: &ExtImageCopyCaptureFrameV1,
        event: ext_image_copy_capture_frame_v1::Event,
        &id: &usize,
        _: &Connection,
        qh: &QueueHandle<Self>,
    ) {
        use ext_image_copy_capture_frame_v1::Event;
        match event {
            Event::Transform {
                transform: WEnum::Value(transform),
            } => {
                if let Some(screen) = state.screen(id) {
                    screen.transform = transform;
                }
            }
            Event::Ready => {
                frame.destroy();
                let Some(screen) = state.screen(id) else {
                    return;
                };
                screen.captured = true;
                if screen.window.is_some() {
                    state.deadline.get_or_insert_with(|| Instant::now() + GRACE);
                    state.font.get_or_insert_with(LabelFont::load);
                } else if state.screens.iter().all(|screen| screen.captured || screen.gone) {
                    // All of it is ready. A capture that goes on would keep windows from being shown without a copy
                    state.clear();
                }
            }
            Event::Failed { .. } => {
                frame.destroy();
                if state.screen(id).is_some_and(|screen| screen.gpu_format.is_some()) {
                    state.without_gpu(id, qh);
                } else {
                    state.lost(id);
                }
            }
            _ => {}
        }
    }
}

impl Dispatch<ZwpLinuxBufferParamsV1, usize> for Overlay {
    fn event(
        state: &mut Self,
        params: &ZwpLinuxBufferParamsV1,
        event: zwp_linux_buffer_params_v1::Event,
        &id: &usize,
        _: &Connection,
        qh: &QueueHandle<Self>,
    ) {
        params.destroy();
        match event {
            zwp_linux_buffer_params_v1::Event::Created { buffer } => match state.screen(id) {
                Some(screen) => screen.capture(buffer, qh),
                None => buffer.destroy(),
            },
            _ => state.without_gpu(id, qh),
        }
    }

    event_created_child!(Overlay, ZwpLinuxBufferParamsV1, [
        zwp_linux_buffer_params_v1::EVT_CREATED_OPCODE => (WlBuffer, ()),
    ]);
}

impl Dispatch<WlCallback, usize> for Overlay {
    fn event(
        state: &mut Self,
        _: &WlCallback,
        _: wl_callback::Event,
        &id: &usize,
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        if let Some(window) = state.screen(id).and_then(|screen| screen.window.as_mut()) {
            window.drawing = false;
        }
    }
}

impl Dispatch<WlOutput, Watched> for Overlay {
    fn event(
        state: &mut Self,
        _: &WlOutput,
        event: wl_output::Event,
        _: &Watched,
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        // Also once for the mode it has, which gets the memory ready the first time
        if matches!(event, wl_output::Event::Mode { .. }) {
            state.changed = Some(Instant::now());
        }
    }
}

impl Dispatch<WlSeat, ()> for Overlay {
    fn event(state: &mut Self, seat: &WlSeat, event: wl_seat::Event, (): &(), _: &Connection, qh: &QueueHandle<Self>) {
        let wl_seat::Event::Capabilities {
            capabilities: WEnum::Value(capabilities),
        } = event
        else {
            return;
        };
        // With the last keyboard or mouse gone its object stays silent, also once there is one again
        if !capabilities.contains(Capability::Pointer) {
            state.pointer = None;
        } else if state.pointer.is_none() {
            state.pointer = Some(seat.get_pointer(qh, ()));
        }
        if !capabilities.contains(Capability::Keyboard) {
            state.keyboard = None;
        } else if state.keyboard.is_none() {
            state.keyboard = Some(seat.get_keyboard(qh, ()));
        }
    }
}

impl Dispatch<WlPointer, ()> for Overlay {
    fn event(
        state: &mut Self,
        pointer: &WlPointer,
        event: wl_pointer::Event,
        (): &(),
        _: &Connection,
        qh: &QueueHandle<Self>,
    ) {
        match event {
            wl_pointer::Event::Enter {
                serial,
                surface,
                surface_x,
                surface_y,
            } => {
                let device = state.globals.cursor_shapes.get_pointer(pointer, qh, ());
                device.set_shape(serial, Shape::Crosshair);
                device.destroy();
                state.hovered = state
                    .screens
                    .iter()
                    .find(|screen| screen.window.as_ref().is_some_and(|window| window.surface == surface))
                    .map(|screen| screen.id);
                if state
                    .drag
                    .as_ref()
                    .is_none_or(|drag| Some(drag.screen) == state.hovered)
                {
                    state.moved(surface_x, surface_y);
                }
            }
            wl_pointer::Event::Motion {
                surface_x, surface_y, ..
            } if state
                .drag
                .as_ref()
                .is_none_or(|drag| Some(drag.screen) == state.hovered) =>
            {
                state.moved(surface_x, surface_y);
            }
            wl_pointer::Event::Button {
                button: BTN_LEFT,
                state: WEnum::Value(button),
                ..
            } => {
                if button == ButtonState::Released {
                    state.released();
                } else if let Some(screen) = state.hovered {
                    state.drag = Some(Drag {
                        screen,
                        anchor: state.position,
                    });
                }
            }
            _ => {}
        }
    }
}

impl Dispatch<WlKeyboard, ()> for Overlay {
    fn event(
        state: &mut Self,
        _: &WlKeyboard,
        event: wl_keyboard::Event,
        (): &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        let wl_keyboard::Event::Key {
            key,
            state: WEnum::Value(key_state),
            ..
        } = event
        else {
            return;
        };
        let pressed = key_state == KeyState::Pressed;
        match key {
            KEY_ESC if pressed => state.outcome = Some(Outcome::Cancelled),
            KEY_SPACE => state.moving = pressed,
            KEY_LEFTSHIFT | KEY_RIGHTSHIFT => {
                state.square = pressed;
                state.mark_dirty();
            }
            _ => {}
        }
    }
}

impl Dispatch<WlRegistry, GlobalListContents> for Overlay {
    fn event(
        state: &mut Self,
        registry: &WlRegistry,
        event: wl_registry::Event,
        _: &GlobalListContents,
        _: &Connection,
        qh: &QueueHandle<Self>,
    ) {
        match event {
            wl_registry::Event::Global { name, interface, .. } if interface == WlOutput::interface().name => {
                let _: WlOutput = registry.bind(name, 2, qh, Watched);
            }
            // A removed output's memory is freed too. What else goes is rare
            wl_registry::Event::GlobalRemove { .. } => state.changed = Some(Instant::now()),
            _ => {}
        }
    }
}

delegate_noop!(Overlay: WlCompositor);
delegate_noop!(Overlay: WlSubcompositor);
delegate_noop!(Overlay: WlSubsurface);
delegate_noop!(Overlay: WlRegion);
delegate_noop!(Overlay: WlShmPool);
delegate_noop!(Overlay: WpViewporter);
delegate_noop!(Overlay: WpViewport);
delegate_noop!(Overlay: WpSinglePixelBufferManagerV1);
delegate_noop!(Overlay: WpCursorShapeManagerV1);
delegate_noop!(Overlay: WpCursorShapeDeviceV1);
delegate_noop!(Overlay: ZwlrLayerShellV1);
delegate_noop!(Overlay: ExtOutputImageCaptureSourceManagerV1);
delegate_noop!(Overlay: ExtImageCaptureSourceV1);
delegate_noop!(Overlay: ExtImageCopyCaptureManagerV1);
delegate_noop!(Overlay: ignore ZwpLinuxDmabufV1);
delegate_noop!(Overlay: ignore WlShm);
delegate_noop!(Overlay: ignore WlBuffer);
delegate_noop!(Overlay: ignore WlSurface);
delegate_noop!(Overlay: ignore WlOutput);
