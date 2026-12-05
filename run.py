"""Start sssh (super-ssh).

    .venv\\Scripts\\pythonw.exe run.py            -> the GUI
    run.py --proxy --target i-... --port 22 ... -> proxy-helper mode (started by PuTTY)
"""

import sys


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "--proxy":
        from src.proxy_helper import main as proxy_main

        sys.exit(proxy_main(sys.argv[1:]))

    from src.gui import run

    run()


if __name__ == "__main__":
    main()
