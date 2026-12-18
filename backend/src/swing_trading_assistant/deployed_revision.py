"""The deployed revision a running container can read about itself (W-47 Part B, 18.1).

``tools/release/stage_release.py`` writes ``ENV EXECUTION_DIAGNOSTICS_REVISION=<40-hex>``
into every staged image. The name is historical (18.9 Q4: kept). The helper returns the
value only when it is exactly 40 lowercase hex characters, otherwise ``None``: a row written
with ``None`` keeps the null, and the docs/27 v3 analysis reads such a MATURED state INVALID
(``MATERIALISATION_REVISION_UNVERIFIED``), so an unknown revision fails closed.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

REVISION_ENVIRONMENT_KEY = "EXECUTION_DIAGNOSTICS_REVISION"
_REVISION = re.compile(r"[0-9a-f]{40}\Z")


def deployed_revision(env: Mapping[str, str] | None = None) -> str | None:
    """The 40-hex deployed revision, or None when absent or malformed."""
    value = (os.environ if env is None else env).get(REVISION_ENVIRONMENT_KEY)
    if not isinstance(value, str) or _REVISION.fullmatch(value) is None:
        return None
    return value
