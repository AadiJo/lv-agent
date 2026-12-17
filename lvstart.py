"""What the `lv` command starts. It stays this small because Python compiles it anew each time, and keeps the compiled
form of what it imports."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))  # the bundled python does not look there
import lvkept  # noqa: E402

lvkept.start(sys.argv[1:])
