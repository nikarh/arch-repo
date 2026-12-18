NAME = backlight-glide
CC ?= cc
CFLAGS ?= -O2
BIN ?= $(CURDIR)/target

# Every warning that applies, as errors
WARNINGS = -D_GNU_SOURCE -std=c17 -Wall -Wextra -Wpedantic -Werror -Wconversion -Wsign-conversion -Wshadow -Wformat=2 \
	-Wformat-overflow=2 -Wformat-truncation=2 -Wcast-qual -Wcast-align=strict -Wstrict-prototypes \
	-Wmissing-prototypes -Wmissing-declarations -Wnull-dereference -Wdouble-promotion -Wvla -Wwrite-strings \
	-Wundef -Wpointer-arith -Wredundant-decls -Wswitch-enum -Wjump-misses-init -Wlogical-op -Wduplicated-cond \
	-Wduplicated-branches -Wfloat-equal -Wstack-protector -Walloca -Wimplicit-fallthrough=5 -Wstrict-overflow=2
LIBS_CFLAGS = $(shell pkg-config --cflags libsystemd)
LIBS = $(shell pkg-config --libs libsystemd) -lm

$(BIN)/$(NAME): $(NAME).c
	mkdir -p "$(BIN)"
	$(CC) $(CPPFLAGS) $(CFLAGS) $(WARNINGS) $(LIBS_CFLAGS) -o $@ $< $(LDFLAGS) $(LIBS)

# Static analysis at its strictest, and a build with the sanitizers for a run (see README.md)
check:
	gcc $(WARNINGS) -O2 -fanalyzer -Wanalyzer-too-complex $(LIBS_CFLAGS) -fsyntax-only $(NAME).c
	clang -D_GNU_SOURCE -std=c17 -Weverything -Werror -Wno-declaration-after-statement -Wno-padded -Wno-unsafe-buffer-usage \
		-Wno-pre-c11-compat -Wno-c++98-compat $(LIBS_CFLAGS) -fsyntax-only $(NAME).c
	clang-tidy --quiet --warnings-as-errors='*' $(NAME).c -- -D_GNU_SOURCE -std=c17 $(LIBS_CFLAGS)
	cppcheck --enable=all --inconclusive --check-level=exhaustive --error-exitcode=1 --std=c11 -D_GNU_SOURCE \
		--suppress=missingIncludeSystem --suppress=checkersReport --inline-suppr $(NAME).c
	scan-build --status-bugs -enable-checker alpha.security,alpha.unix,alpha.core,optin.portability \
		clang -D_GNU_SOURCE -std=c17 $(LIBS_CFLAGS) -c -o /dev/null $(NAME).c
	mkdir -p "$(BIN)"
	clang -D_GNU_SOURCE -std=c17 -g -O1 -fno-omit-frame-pointer -fsanitize=address,undefined,leak,float-divide-by-zero,integer \
		-fno-sanitize-recover=all $(LIBS_CFLAGS) -o $(BIN)/$(NAME)-sanitized $(NAME).c $(LIBS)

clean:
	rm -rf "$(BIN)"

.PHONY: check clean
