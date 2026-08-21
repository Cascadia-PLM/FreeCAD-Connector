"""multipart/form-data builder for urllib (no third-party deps).

Node's undici FormData parser is strict on two points the SolidWorks add-in
learned the hard way (CascadiaApiClient.cs NewMultipartForm): the boundary
must be UNQUOTED in Content-Type, and the name/filename parameters in each
part's Content-Disposition must be QUOTED. Both are honoured here.
"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from typing import List, Optional, Tuple, Union


@dataclass
class FileField:
    filename: str
    content: bytes
    content_type: str = "application/octet-stream"


MultipartField = Tuple[str, Union[str, FileField]]


def make_boundary() -> str:
    return "----CascadiaForm" + secrets.token_hex(16)


def _quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_multipart(fields: List[MultipartField], boundary: Optional[str] = None) -> Tuple[bytes, str]:
    """Return (body_bytes, content_type_header_value)."""
    boundary = boundary or make_boundary()
    crlf = b"\r\n"
    delim = ("--" + boundary).encode("ascii")
    parts: List[bytes] = []
    for name, value in fields:
        parts.append(delim + crlf)
        if isinstance(value, FileField):
            disp = (f"Content-Disposition: form-data; name={_quote(name)}; "
                    f"filename={_quote(os.path.basename(value.filename))}")
            parts.append(disp.encode("utf-8") + crlf)
            parts.append(f"Content-Type: {value.content_type}".encode("ascii") + crlf + crlf)
            parts.append(value.content + crlf)
        else:
            parts.append(f"Content-Disposition: form-data; name={_quote(name)}".encode("utf-8") + crlf + crlf)
            parts.append(str(value).encode("utf-8") + crlf)
    parts.append(("--" + boundary + "--").encode("ascii") + crlf)
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def mime_type_for(filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower()
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".pdf": "application/pdf",
        ".step": "application/step",
        ".stp": "application/step",
        ".iges": "application/iges",
        ".igs": "application/iges",
        ".stl": "model/stl",
        ".glb": "model/gltf-binary",
        ".gltf": "model/gltf+json",
        ".obj": "model/obj",
    }.get(ext, "application/octet-stream")
