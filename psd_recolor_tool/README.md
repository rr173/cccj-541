# psd_recolor

A dependency-free, streaming, in-process tool that replaces one rectangular
colour swatch of one pixel layer in an 8-bit RGB **PSD** or **PSB** master and
writes a fully editable delivery file whose merged composite preview is
recomputed to match.

It exists because pulling a whole layer into memory (the usual approach with
`psd-tools`) hits image-allocation limits even when only a tiny swatch is
needed, and editing pixels on an extracted image does not update the merged
preview stored inside the document. `psd_recolor` never materialises a full
layer or full canvas: only the scanlines and bytes overlapping the revision
rectangle are decoded.

## Public API

```python
from psd_recolor import recolor, PSDRecolorError

recolor(
    source_path,      # input .psd/.psb, opened read-only, never modified
    layer_position,   # 0-based index, top-to-bottom display order
    (x0, y0, x1, y1), # revision rectangle, origin at canvas top-left
    sample,           # row-major RGB8 bytes, (rect_w * rect_h * 3)
    output_path,      # must differ from the source; replaced atomically
)
```

The call is reusable: invoke it repeatedly in one Python process for a stream
of masters. On any invalid request or malformed document it raises
`PSDRecolorError`, leaves the source untouched, and leaves the output path
exactly as it was (an existing delivery file keeps every byte; a previously
absent path stays absent). The output is written to a temporary file and
`os.replace`d into place only after the whole input has been validated.

## Guarantees

* Source file type (PSD vs PSB), canvas size and layer order are preserved.
  Same-named layers remain addressable by position.
* The edited layer's RGB inside the rectangle equals the supplied sample
  exactly. Every other pixel, the alpha channel, layer position, name,
  visibility and opacity are preserved, as are all other layers.
* The merged composite inside the rectangle is recomputed with ordinary
  normal source-over blending, honouring per-pixel alpha and layer opacity,
  and matches an independent blend within one 8-bit level per channel.
  Composite pixels outside the rectangle keep the bytes saved in the source.
* Both raw and PackBits RLE channel/compression encodings are read and
  rewritten, for PSD (version 1) and PSB (version 2).

## Supported document class

8-bit RGB documents with an RGB composite preview, ordinary normal-blend
pixel layers only (no groups, masks, clipping or layer effects), a visible,
fully opaque bottom layer covering the whole canvas; other layers may be
offset. Layers and preview use raw or RLE encoding. Anything outside this
class, and every structural/codec violation, is rejected with an error that
names the area at fault — document structure, a specific layer channel, or
the composite preview — including corruptions outside the revision
rectangle.

## Memory behaviour

The full-document parse validates every RLE row but only retains offsets and
small row-length tables; pixel buffers are limited to the rows intersecting
the edit rectangle. On a 12288×12288 two-layer RLE master with a 128×128
swatch, the measured peak RSS increase of the processing process is roughly
11 MiB, well under the 96 MiB budget (see `tests/test_large_memory.py`).

## Command line

```bash
python -m psd_recolor input.psd --layer 2 --rect 100 200 164 264 \
    --sample patch.rgb --output delivered.psd
```

`patch.rgb` holds raw row-major RGB8 of `width * height * 3` bytes. A
rejected document exits with status 2 and a message on stderr.

## Tests

```bash
python -I tests/test_recolor.py     # functional correctness, PSD + PSB
python -I tests/test_malformed.py   # malformed-input rejection / atomicity
python -I tests/test_large_memory.py  # 12288^2 RSS budget + verification
```

The package itself uses only the Python standard library; the test fixtures
and the independent verifier live under `tests/`.
