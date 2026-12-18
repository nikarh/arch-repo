NAME = volume-glide
CC ?= cc
CFLAGS ?= -O2
BIN ?= $(CURDIR)/target

# The strict checks are tools/c-check/run, on CI
LIBS_CFLAGS = $(shell pkg-config --cflags libpulse libsystemd)
LIBS = $(shell pkg-config --libs libpulse libsystemd) -lm

$(BIN)/$(NAME): $(NAME).c
	mkdir -p "$(BIN)"
	$(CC) -D_GNU_SOURCE -std=c17 -Wall -Wextra $(CPPFLAGS) $(CFLAGS) $(LIBS_CFLAGS) -o $@ $< $(LDFLAGS) $(LIBS)

clean:
	rm -rf "$(BIN)"

.PHONY: clean
