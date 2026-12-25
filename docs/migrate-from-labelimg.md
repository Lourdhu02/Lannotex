# Coming from LabelImg

Lannotex can import the Pascal VOC XML and YOLO box labels created by LabelImg. Keep the
original images available, since the imported project references them in place.

## Import a LabelImg folder

1. Create a Lannotex project with **Object detection** or **Combined pipeline**.
2. Choose **Project → Import dataset folder…** and select the parent folder of the images
   and annotations. For Pascal VOC, keep each XML next to its image or use the standard
   `Annotations/` and `JPEGImages/` folders under that parent. For a single VOC XML, use
   **Project → Import annotations…** instead.
3. For YOLO, keep files such as `example.jpg` and `example.txt` together with
   `classes.txt` in the folder. Leave the class names in their original order, since their
   line numbers determine the names for the numeric class IDs.
4. Open an imported image and compare the box positions and labels with your old project.
   The import summary reports skipped shapes and files it could not match.

Lannotex stores imported annotations in the project's SQLite database. Changes made in
Lannotex leave the original LabelImg XML and TXT files unchanged.

## Keyboard shortcuts

| Action | LabelImg | Lannotex |
| --- | --- | --- |
| Draw a box | `W` | `B` selects the box tool |
| Next image | `D` | `Alt+Right` |
| Previous image | `A` | `Alt+Left` |
| Save | `Ctrl+S` | `Ctrl+S` |
| Duplicate the selected box | `Ctrl+D` | `Ctrl+D` |
| Delete the selected box | `Delete` | `Delete` |

Open **Help → Keyboard & preferences** to rebind **Box**, **Next**, and **Previous** to
`W`, `D`, and `A`. Lannotex requires a distinct key combination for every binding.

## Export back to LabelImg

Choose **Project → Export…**, then select **Pascal VOC** or **YOLO boxes**. If prompted
for a YOLO train/validation/test split, choose **No** to keep one set. Export to a new
folder, then open the exported image folder in LabelImg and point it at the matching
annotations if those are stored separately.
