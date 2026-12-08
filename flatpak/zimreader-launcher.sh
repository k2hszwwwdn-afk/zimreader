#!/bin/sh
export QTWEBENGINEPROCESS_PATH=/app/lib/libexec/QtWebEngineProcess
exec python3 /app/share/zimreader/zimreader.py "$@"
