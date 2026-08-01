"""Make an OOXML package byte-reproducible.

A ``.pptx`` is a zip, and two things inside it move on their own:

* every zip entry carries the local ``mtime`` at the moment it was written;
* python-pptx builds one embedded ``.xlsx`` workbook per chart (that is what
  makes the chart *editable* rather than a picture), and XlsxWriter stamps
  ``dcterms:created`` in that workbook's ``docProps/core.xml`` with the current
  time to the second.

Both make the file differ between two runs of the same payload. That matters
here for a concrete reason and not for tidiness: ``artifacts.sha256`` is what
lets "send me that deck again" be a lookup instead of a rebuild, and a hash that
changes every second means nothing. It is also the only way a golden test can
exist.

This module rewrites the archive with fixed timestamps, recursing one level into
embedded workbooks and pinning their created/modified stamps to the same fixed
date. Nothing else in the parts is touched — the XML is byte-identical, only its
envelope is normalised.
"""

from __future__ import annotations

import io
import re
import zipfile

__all__ = ["FIXED_DATE_TIME", "FIXED_W3CDTF", "normalise"]

# 1980-01-01 is the earliest date the zip format can store, and it is the
# convention reproducible-build tooling settled on.
FIXED_DATE_TIME = (1980, 1, 1, 0, 0, 0)
FIXED_W3CDTF = "1980-01-01T00:00:00Z"

_DCTERMS = re.compile(
    rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*(</dcterms:(?:created|modified)>)"
)


def _pin_dates(blob: bytes) -> bytes:
    return _DCTERMS.sub(rb"\g<1>" + FIXED_W3CDTF.encode() + rb"\g<2>", blob)


def _rewrite(raw: bytes, *, recurse: bool) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as source, \
            zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for item in source.infolist():
            blob = source.read(item.filename)
            if item.filename.endswith("core.xml"):
                blob = _pin_dates(blob)
            elif recurse and item.filename.endswith(".xlsx"):
                blob = _rewrite(blob, recurse=False)
            info = zipfile.ZipInfo(item.filename, date_time=FIXED_DATE_TIME)
            info.compress_type = item.compress_type
            info.external_attr = item.external_attr
            info.create_system = 0
            target.writestr(info, blob)
    return out.getvalue()


def normalise(raw: bytes) -> bytes:
    """Return ``raw`` with every clock-derived value pinned. Same input, same output."""
    return _rewrite(raw, recurse=True)
