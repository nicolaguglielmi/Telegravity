import sys

# Hook commands run on every agent event: dispatch before importing the server
# (MCP SDK + python-telegram-bot) so they start fast.
if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] in {
    "hook",
    "install-hooks",
    "uninstall-hooks",
}:
    from .hook_cli import main as _hook_main

    sys.exit(_hook_main(sys.argv[1:]))

from .server import main

if __name__ == "__main__":
    main()
