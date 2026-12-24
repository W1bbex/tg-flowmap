from __future__ import annotations

import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from tg_flowmap.launcher.actions import (  # noqa: E402
    RESERVED_CLI_COMMANDS,
    clean_input_path,
    execute_sast_scan,
    handle_config_action,
    handle_demo_action,
    interactive_menu,
)
from tg_flowmap.launcher.ui import setup_console_utf8, wait_for_exit  # noqa: E402

setup_console_utf8()


def main() -> None:
    if len(sys.argv) > 1:
        first_arg = sys.argv[1].strip().strip('"').strip("'")
        arg_lower = first_arg.lower()
        target_path = clean_input_path(first_arg)

        if len(sys.argv) == 2 and target_path is None and arg_lower in ("demo", "config"):
            exit_code: int | None = 0
            try:
                if arg_lower == "demo":
                    exit_code = handle_demo_action()
                else:
                    exit_code = handle_config_action()
            except (KeyboardInterrupt, EOFError):
                print("\nПрервано пользователем.")
                exit_code = 130
            finally:
                wait_for_exit()
            if isinstance(exit_code, int) and exit_code != 0:
                sys.exit(exit_code)
            return

        if len(sys.argv) == 2 and target_path and not first_arg.startswith("-") and arg_lower not in RESERVED_CLI_COMMANDS:
            exit_code = 0
            try:
                exit_code = execute_sast_scan(target_path)
            except (KeyboardInterrupt, EOFError):
                print("\nПрервано пользователем.")
                sys.exit(130)
            wait_for_exit()
            if isinstance(exit_code, int) and exit_code != 0:
                sys.exit(exit_code)
        else:
            from tg_flowmap.cli import main as cli_main

            cli_main()
        return

    try:
        interactive_menu()
    except (KeyboardInterrupt, EOFError):
        print("\nПрервано пользователем.")
        sys.exit(130)
    finally:
        wait_for_exit()


if __name__ == "__main__":
    main()
