# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-PackageHomePage: https://github.com/paxx12/ai-assistant
# SPDX-FileCopyrightText: Copyright (c) 2026 @paxx12

PREFIX ?= /usr/local
SHAREDIR = $(PREFIX)/share/ai-assistant
BINDIR = $(PREFIX)/bin
PYTHON ?= python3

.PHONY: all install uninstall test dev clean

all:

# The package (daemon, panel, templates, Claude Desktop extension) in SHAREDIR, and
# the `ai-assistant` command in BINDIR. The panel is served from SHAREDIR/ai_assistant/web.
install:
	install -d $(DESTDIR)$(SHAREDIR) $(DESTDIR)$(BINDIR)
	cp -r ai_assistant $(DESTDIR)$(SHAREDIR)/
	find $(DESTDIR)$(SHAREDIR) -name __pycache__ -prune -exec rm -rf {} +
	printf '#!/bin/sh\nPYTHONPATH="%s$${PYTHONPATH:+:$$PYTHONPATH}" exec %s -m ai_assistant "$$@"\n' \
		'$(SHAREDIR)' '$(PYTHON)' > $(DESTDIR)$(BINDIR)/ai-assistant
	chmod 755 $(DESTDIR)$(BINDIR)/ai-assistant

uninstall:
	rm -rf $(DESTDIR)$(SHAREDIR) $(DESTDIR)$(BINDIR)/ai-assistant

test:
	PYTHONDONTWRITEBYTECODE=1 $(PYTHON) tests/test_assistant.py

dev:
	$(PYTHON) dev/dev_server.py --fake-provider --connected

clean:
	find . -name __pycache__ -prune -exec rm -rf {} +
