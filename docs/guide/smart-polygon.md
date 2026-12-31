# Smart polygon

Click an object and Lannotex draws its outline for you, using a
[Segment Anything](https://github.com/facebookresearch/segment-anything) model that runs on
your own computer. Nothing is uploaded, nothing is downloaded behind your back, and the result
is an ordinary polygon you can edit, undo and export like any other.

## Set it up

Smart polygon is optional, so the base install stays small.

1. **Install the runtime** with the `ai` extra:

    ```bash
    uv tool install "lannotex[ai]"      # or: pip install "lannotex[ai]"
    ```

    The standalone downloads do not include it yet.

2. **Get a model** as two ONNX files, an encoder and a decoder, in one folder. Lannotex finds
    them by name: one file with `encoder` in its name and one with `decoder`. Any Segment
    Anything export with the standard inputs works, including those made by
    [samexporter](https://github.com/vietanhdev/samexporter):

    | Model | Size | Speed on a CPU | Licence |
    | --- | --- | --- | --- |
    | **MobileSAM** | about 44 MB | fastest | Apache-2.0 |
    | SAM ViT-B | about 360 MB | slower, more precise edges | Apache-2.0 |

    Start with MobileSAM. These two files were tested with Lannotex; put both in one folder:

    ```bash
    mkdir mobilesam && cd mobilesam
    curl -LO https://github.com/CVHub520/X-AnyLabeling/releases/download/v0.2.0/mobile_sam.encoder.onnx
    curl -LO https://github.com/CVHub520/X-AnyLabeling/releases/download/v0.2.0/sam_vit_h_4b8939.decoder.onnx
    ```

    | File | SHA-256 |
    | --- | --- |
    | `mobile_sam.encoder.onnx` (28 MB) | `2961df55d9092ef6a804796b02a744923797772893fa3de2ad5d9fa26685fd21` |
    | `sam_vit_h_4b8939.decoder.onnx` (16 MB) | `22cf85e35d14182f4b4712364264c06b22edbef63f065189586f080ef4e2f325` |

    They are hosted by the X-AnyLabeling project. On a plain CPU with no GPU, preparing a 741 × 500
    photo took about half a second and each click under 0.1 s. samexporter documents how to
    export other models. Check the licence of any model you use; it applies to the model files,
    not to Lannotex.

3. **Point Lannotex at the folder.** The first time you pick the Smart tool, Lannotex asks for
    it. You can change it later under **Help → Keyboard & preferences → Smart polygon model**.

## Use it

Smart polygon is available in projects that include polygon segmentation.

| Do this | To |
| --- | --- |
| `S`, or the **Smart** tool button | Switch to the tool |
| Click an object | Get a proposed outline, shown dashed |
| Click again inside the object | Add more of it |
| Right-click, or `Shift`-click | Leave an area out |
| `Backspace` | Take back the last click |
| `Enter` | Add the polygon with the current label |
| `Escape` | Clear the clicks and start over |

The tool stays on after `Enter`, so you can click the next object straight away.

The first click on an image takes a moment: the model reads the whole image once (a second or
two with MobileSAM, longer with bigger models). Every click after that answers in a fraction of
a second. Lannotex remembers the last few images, so going back is instant.

## Good to know

- **It works on the preview.** On very large images the model sees the display preview, at most
  2560 px on the long side, so thin details may need a click or two more, or a quick vertex edit.
  Coordinates are still stored at full resolution.
- **Proposals are scratch work.** An outline you have not added with `Enter` is never saved, and
  it is cleared when you move to another image.
- **Outlines are simplified** to at most 300 vertices and always pass the same checks as a
  hand-drawn polygon: no self-intersections, no zero area.
- **Accelerators are used when present.** With an ONNX Runtime build for CUDA, DirectML or Core
  ML installed, Lannotex uses it; otherwise it runs on the CPU.
