from __future__ import annotations

import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from tg_flowmap.launcher.actions import (
    RESERVED_CLI_COMMANDS,
    clean_input_path,
    execute_sast_scan,
    interactive_menu,
)
from tg_flowmap.launcher.ui import setup_console_utf8, wait_for_exit

setup_console_utf8()


def main() -> None:
    if len(sys.argv) > 1:
        first_arg = sys.argv[1].strip().strip('"').strip("'")
        target_path = clean_input_path(first_arg)

        if target_path and not first_arg.startswith("-") and first_arg.lower() not in RESERVED_CLI_COMMANDS:
            try:
                execute_sast_scan(target_path)
            except (KeyboardInterrupt, EOFError):
                print("\nПрервано пользователем.")
            finally:
                wait_for_exit()
        else:
            from tg_flowmap.cli import main as cli_main

            cli_main()
        return

    try:
        interactive_menu()
    except (KeyboardInterrupt, EOFError):
        print("\nПрервано пользователем.")
    finally:
        wait_for_exit()


if __name__ == "__main__":
    main()
