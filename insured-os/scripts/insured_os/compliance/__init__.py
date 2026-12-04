"""The Insured OS compliance engine.

    from insured_os.compliance import check_outgoing, check_application

See engine.py for what each check does and docs/07-compliance.md for the rules.
This is not legal advice.
"""

from .engine import check_application, check_outgoing  # noqa: F401
from .rules import load_rules, rules_version  # noqa: F401

__all__ = ["check_outgoing", "check_application", "load_rules", "rules_version"]
