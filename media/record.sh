#!/usr/bin/env bash
# Records media/setup.mp4 and media/setup.gif from media/setup.tape in a throwaway home directory.
# Needs vhs, ffmpeg and uv, and the database from `media/demo-db.sh up`.
set -euo pipefail
cd "$(dirname "$0")/.."

DEMO_HOME=${DEMO_HOME:-/tmp/demo}
mkdir -p "$DEMO_HOME"
TOOLS="$(dirname "$(command -v uv)"):$(dirname "$(command -v vhs)"):$(dirname "$(command -v ffmpeg)")"

# Only these variables reach Mirqab: nothing from your own config, keys or tokens.
clean() {
    env -i HOME="$DEMO_HOME" \
        XDG_CONFIG_HOME="$DEMO_HOME/.config" XDG_STATE_HOME="$DEMO_HOME/.local/state" \
        XDG_DATA_HOME="$DEMO_HOME/.local/share" XDG_CACHE_HOME="$DEMO_HOME/.cache" XDG_BIN_HOME="$DEMO_HOME/.local/bin" \
        PATH="$DEMO_HOME/.local/bin:$TOOLS:/usr/bin:/bin:/usr/sbin:/sbin" \
        TERM=xterm-256color LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 USER=demo LOGNAME=demo SHELL=/bin/bash \
        "$@"
}

# Fill uv's cache first so the recorded install does not wait on downloads.
clean uv tool install mirqab >/dev/null 2>&1
clean uv tool uninstall mirqab >/dev/null
rm -rf "${DEMO_HOME:?}/.config/mirqab" "${DEMO_HOME:?}/.local/state/mirqab" "${DEMO_HOME:?}"/mirqab-*

clean vhs media/setup.tape
echo "terminal width in the take: $(cat "$DEMO_HOME/.columns") columns"
ffmpeg -v error -y -i media/setup.mp4 \
    -vf "fps=10,split[a][b];[a]palettegen=max_colors=64:stats_mode=diff[p];[b][p]paletteuse=dither=none:diff_mode=rectangle" \
    -loop 0 media/setup.gif
ls -l media/setup.mp4 media/setup.gif
