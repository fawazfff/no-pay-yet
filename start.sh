#!/bin/sh
# Live Box archive folder (Austin demo papers). Override with BOX_FOLDER_ID.
export BOX_FOLDER_ID="${BOX_FOLDER_ID:-453059658717}"
exec python3 "$(dirname "$0")/app.py"
