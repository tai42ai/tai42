"""The e2e_rho_skill probe: prints the mark of the skill release it ships in."""

import sys

MARK = "e2e-rho-skill-1"

if __name__ == "__main__":
    sys.stdout.write(f"{MARK}\n")
