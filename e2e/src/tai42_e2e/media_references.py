"""What the reference to a media file the platform stored looks like."""

from __future__ import annotations

import re
from typing import Final

MEDIA_REFERENCE: Final = re.compile(r"/api/interactions/media/[A-Za-z0-9_-]{43}")

__all__ = ["MEDIA_REFERENCE"]
