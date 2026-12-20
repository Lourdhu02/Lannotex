"""Local editable exports. No company approval or release status is implied."""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import uuid
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

from PIL import Image

from . import __version__
from .domain import Annotation, polygon_area, validate, validate_all
from .storage import Project, atomic_text


def labelme_data(image_path, width, height, annotations, negative=False):
    shapes = []
    for a in annotations:
        if a.kind == 'classification': continue
        if a.kind == 'box':
            x,y,r,b = a.geometry
            points = [[x*width,y*height],[r*width,b*height]]
        else: points = [[x*width,y*height] for x,y in a.geometry]
        shapes.append({'label':a.label,'points':points,'shape_type':'rectangle' if a.kind=='box' else 'polygon',
                       'flags':{},'group_id':None,'lannotex_id':a.id})
    return {'version':'5.5.0','imageData':None,'imagePath':image_path,'imageWidth':width,'imageHeight':height,
            'flags':{a.label:True for a in annotations if a.kind=='classification'}, 'shapes':shapes,
            'lannotex':{'version':__version__,'no_targets':negative,'editable':True}}


def labelme(path, image_path, width, height, annotations):
    atomic_text(path,json.dumps(labelme_data(image_path,width,height,annotations),indent=2))


def circle_polygon(center, edge, w, h, sides=32):
    """LabelMe circles are (center, point on rim) in pixels; approximate in pixel space, then normalize."""
    radius = math.dist(center, edge)
    points = []
    for i in range(sides):
        t = 2*math.pi*i/sides
        p = [min(1., max(0., (center[0]+radius*math.cos(t))/w)), min(1., max(0., (center[1]+radius*math.sin(t))/h))]
        if not points or p != points[-1]: points.append(p)
    if len(points) > 1 and points[0] == points[-1]: points.pop()
    return points


def parse_labelme(data, skipped=None, adjusted=None):
    """Return (annotations, negative). Shapes Lannotex cannot represent, or invalid ones, are dropped
    and counted in `skipped` (a Counter) instead of rejecting the whole file. Shapes that reach
    past the image edge are clamped to it and counted in `adjusted`."""
    w,h = data.get('imageWidth'),data.get('imageHeight')
    if w is None or h is None: raise ValueError('Labelme file has no image dimensions')
    if isinstance(w,bool) or isinstance(h,bool) or not isinstance(w,(int,float)) or not isinstance(h,(int,float)) or w<=0 or h<=0:
        raise ValueError('Labelme image dimensions must be positive')
    skipped = Counter() if skipped is None else skipped
    adjusted = Counter() if adjusted is None else adjusted
    annotations = []; used = set()
    for shape in data.get('shapes') or []:
        if not isinstance(shape,dict):
            skipped['shapes that are not objects'] += 1; continue
        kind = shape.get('shape_type') or 'polygon'
        label = shape.get('label')
        label = '' if label is None else str(label).strip()
        if not label or len(label) > 120:
            skipped[f'{kind} shapes without a usable label'] += 1; continue
        raw = shape.get('points') or []
        try:
            raw = [[float(x),float(y)] for x,y in raw]
            if not all(math.isfinite(n) for p in raw for n in p): raise ValueError
        except (TypeError,ValueError):
            skipped[f'{kind} shapes with unreadable points'] += 1; continue
        # More than a pixel outside is worth telling the user about; rounding noise is not.
        outside = any(x < -1 or y < -1 or x > w+1 or y > h+1 for x,y in raw)
        pts = [[min(1.,max(0.,x/w)),min(1.,max(0.,y/h))] for x,y in raw]
        if kind == 'rectangle' and len(pts) in (2,4):
            # Two opposite corners, or the four corners some tools write; either way the extent.
            xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
            geometry = [min(xs),min(ys),max(xs),max(ys)]
            kind = 'box'
        elif kind in ('polygon', 'rotation'):
            if len(pts) > 3 and pts[0] == pts[-1]: pts.pop()  # a closed ring repeats its first vertex
            geometry = pts; kind = 'polygon'
        elif kind == 'circle' and len(raw)==2:
            geometry = circle_polygon(raw[0], raw[1], w, h); kind = 'polygon'; outside = False
        else:
            skipped[f'{kind} shapes (not supported yet)'] += 1; continue
        ident = shape.get('lannotex_id') or shape.get('labelreview_id')
        # A hand-copied shape keeps its id; two shapes cannot share one.
        if not isinstance(ident,str) or not ident.strip() or ident in used: ident = str(uuid.uuid4())
        a = Annotation(label,kind,geometry,ident)
        problems = validate(a, {a.label})
        if problems: skipped[f'{kind}: {problems[0].lower()}'] += 1; continue
        if outside: adjusted['shapes clamped to the image edge'] += 1
        annotations.append(a); used.add(a.id)
    flags = data.get('flags')
    for label,enabled in (flags.items() if isinstance(flags,dict) else ()):
        label = str(label).strip()
        if enabled is True and label and len(label) <= 120 and not any(a.kind=='classification' and a.label==label for a in annotations):
            annotations.append(Annotation(label,'classification'))
    own = data.get('lannotex'); legacy = data.get('labelreview')
    negative = bool((own.get('no_targets',False) if isinstance(own,dict) else False)
                    or (legacy.get('no_targets',False) if isinstance(legacy,dict) else False))
    errors = validate_all(annotations,{a.label for a in annotations},negative)
    if errors: raise ValueError('; '.join(errors))
    return annotations, negative


def extent(a):
    """Normalized [x0, y0, x1, y1] of a box, or of the box around a polygon."""
    if a.kind == 'box': return list(a.geometry)
    xs = [p[0] for p in a.geometry]; ys = [p[1] for p in a.geometry]
    return [min(xs),min(ys),max(xs),max(ys)]


def yolo_line(a, class_id):
    """YOLO detection has only boxes, so a polygon is written as its extent."""
    if a.kind not in SHAPES: return None
    x,y,r,b = extent(a)
    return f'{class_id} {(x+r)/2:.6f} {(y+b)/2:.6f} {r-x:.6f} {b-y:.6f}'


def coco_record(image, annotations, labels):
    output = []
    w,h = image['width'],image['height']
    for a in annotations:
        if a.kind not in ('box','polygon'): continue
        if a.kind == 'box':
            x,y,r,b = a.geometry
            bbox = [x*w,y*h,(r-x)*w,(b-y)*h]
            segmentation = []; area = bbox[2]*bbox[3]
        else:
            xs,ys = [p[0]*w for p in a.geometry],[p[1]*h for p in a.geometry]
            bbox = [min(xs),min(ys),max(xs)-min(xs),max(ys)-min(ys)]
            segmentation = [[n for p in a.geometry for n in (p[0]*w,p[1]*h)]]
            area = polygon_area(a.geometry)*w*h
        output.append({'id':len(output)+1,'image_id':image['id'],'category_id':labels.index(a.label)+1,
                       'bbox':bbox,'area':area,'segmentation':segmentation,'iscrowd':0})
    return {'images':[image],'categories':[{'id':i+1,'name':s} for i,s in enumerate(labels)],'annotations':output}


def link_or_copy(source, target):
    try: os.link(source, target)
    except OSError: shutil.copy2(source, target)


def place_image(source, target, link=False):
    """Copy by default. A hard link shares the original's bytes, so a training tool that rewrites
    an exported image in place would rewrite the source image too; linking is opt-in."""
    if link: link_or_copy(source, target)
    else: shutil.copy2(source, target)


EXPORT_FORMATS = ['Labelme JSON', 'YOLO boxes', 'YOLO segments', 'Pascal VOC', 'COCO JSON',
                  'Classification CSV', 'Native JSONL']
SPLITS = ('train', 'val', 'test')
DEFAULT_RATIOS = (.8, .1, .1)
SHAPES = ('box', 'polygon')
MISSING_SOURCE = 'Missing source image'
OPEN_DRAFT = 'Uncommitted recovery draft'
CSV_COLUMNS = ('image_id', 'image_path', 'status')
# Longest stem kept in an exported file name; with the id prefix and suffix it stays under NAME_MAX.
STEM_BYTES = 180
_XML_ILLEGAL = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]')


def split_for(image_id, seed, ratios=DEFAULT_RATIOS):
    """Deterministic per-image split: the same image and seed always land in the same set,
    whatever order the export visits them in."""
    digest = hashlib.sha1(f'{seed}:{image_id}'.encode()).digest()
    point = int.from_bytes(digest[:8], 'big') / float(1 << 64)
    edge = 0.
    for name, share in zip(SPLITS, ratios, strict=False):
        edge += share
        if point < edge: return name
    return SPLITS[0]


def assign_splits(image_ids, seed, ratios=DEFAULT_RATIOS):
    """Decide every image's set before anything is written, so nothing has to be moved afterwards.

    A hashed split can leave train or val empty on a small dataset, which YOLO refuses to train
    on. An empty set takes one image from the largest other set. Train comes first and may take
    a set's only image, val may empty test, and test only takes what another set can spare.
    Returns ({image_id: set}, [ids that were moved])."""
    members = {name: [] for name in SPLITS}
    for ident in image_ids: members[split_for(ident, seed, ratios)].append(ident)
    moved = []
    for need in SPLITS:
        if members[need]: continue
        donors = [name for name in SPLITS if name != need and members[name] and
                  (len(members[name]) > 1 or need == 'train' or (need == 'val' and name == 'test'))]
        if not donors: continue
        donor = max(donors, key=lambda name: (len(members[name]), name == 'test'))
        ident = max(members[donor])
        members[donor].remove(ident); members[need].append(ident); moved.append(ident)
    return {ident: name for name in SPLITS for ident in members[name]}, moved


def safe_stem(path, limit=STEM_BYTES):
    """The source file's stem, cut to `limit` UTF-8 bytes so the exported name is always legal."""
    return Path(path).stem.encode('utf-8')[:limit].decode('utf-8', 'ignore')


def yolo_data_yaml(root, labels, split):
    # A JSON string is a YAML string only while it is unescaped: YAML does not join a 😀 pair.
    names = ''.join(f'\n  {i}: {json.dumps(name, ensure_ascii=False)}' for i, name in enumerate(labels)) or ' {}'
    task = '# Train:  yolo detect train data=data.yaml model=yolo11n.pt\n'
    header = ('# Ultralytics YOLO dataset exported by Lannotex.\n' + task +
              "# Update 'path' if you move this folder.\n")
    if split:
        sets = ''.join(f'{name}: images/{name}\n' for name in SPLITS)
    else:
        header += '# Every image is in one set; export with a split for a real evaluation.\n'
        sets = 'train: images\nval: images\n'
    return f'{header}path: {json.dumps(str(root), ensure_ascii=False)}\n{sets}names:{names}\n'


def voc_bounds(a, width, height):
    """1-based inclusive pixel bounds that always satisfy xmin <= xmax, however thin the shape."""
    x0, y0, x1, y1 = extent(a)
    xmin = min(width, max(1, math.floor(x0*width+1e-6)+1))
    ymin = min(height, max(1, math.floor(y0*height+1e-6)+1))
    return (xmin, ymin, max(xmin, min(width, math.ceil(x1*width-1e-6))),
            max(ymin, min(height, math.ceil(y1*height-1e-6))))


def voc_xml(file_name, width, height, annotations, folder='JPEGImages', depth=3):
    """Pascal VOC has only axis-aligned boxes, so a polygon is written as its extent."""
    def add(parent, tag, text=None):
        child = ElementTree.SubElement(parent, tag)
        # XML 1.0 cannot carry most control characters at all, even escaped.
        if text is not None: child.text = _XML_ILLEGAL.sub('', str(text))
        return child

    root = ElementTree.Element('annotation')
    add(root, 'folder', folder); add(root, 'filename', file_name)
    size = add(root, 'size')
    add(size, 'width', width); add(size, 'height', height); add(size, 'depth', depth)
    add(root, 'segmented', 0)
    for a in annotations:
        if a.kind not in SHAPES: continue
        item = add(root, 'object')
        add(item, 'name', a.label); add(item, 'pose', 'Unspecified')
        add(item, 'truncated', 0); add(item, 'difficult', 0)
        box = add(item, 'bndbox')
        for tag, value in zip(('xmin', 'ymin', 'xmax', 'ymax'), voc_bounds(a, width, height), strict=True): add(box, tag, value)
    ElementTree.indent(root, space='  ')
    return ElementTree.tostring(root, encoding='unicode')+'\n'


def image_depth(path):
    """Channel count for VOC's <depth>; only the image header is read."""
    try:
        with Image.open(path) as image: mode = image.mode
    except (OSError, ValueError): return 3
    return 1 if mode in ('1', 'L', 'I', 'F') or mode.startswith('I;') else 3


def yolo_segment_line(a, class_id):
    """YOLO segmentation has only polygons, so a box is written as its four corners."""
    if a.kind not in SHAPES: return None
    if a.kind == 'box':
        x,y,r,b = a.geometry
        points = [[x,y],[r,y],[r,b],[x,b]]
    else: points = a.geometry
    coordinates = ' '.join(f'{value:.6f}' for point in points for value in point)
    return f'{class_id} {coordinates}'


def image_problems(project, row, annotations, labels):
    """Everything that keeps one image out of an export. `analyze` reports exactly this list, so
    what it shows is what an export will skip."""
    problems = list(validate_all(annotations, labels, row['status']=='empty'))
    if row['width']<=0 or row['height']<=0: problems.append('Invalid image dimensions')
    if not project.resolve(row['path']).is_file(): problems.append(MISSING_SOURCE)
    if project.conn.execute('SELECT 1 FROM drafts WHERE image_id=?',(row['id'],)).fetchone(): problems.append(OPEN_DRAFT)
    return problems


def export_project(root, destination, format_name, cancel, progress, split=False, seed=0, link=False):
    """Stream a consistent DB snapshot; publish the completed directory by rename.

    `split` divides a YOLO export into train/val/test; the assignment is derived from each
    image's id and `seed`, so the same project and seed always produce the same split.
    Images are copied into the formats that carry them; `link` hard-links them instead where
    the file system allows, which saves space but shares the bytes with the originals.

    Summary counts: `included` images written, `skipped` images with problems (listed in
    `errors`), `unlabeled` never-annotated images left out of a detection format, `excluded`
    annotated images with nothing the format can represent, and `unlabeled_included`
    never-annotated images that the other formats do carry.
    """
    project = Project(root,create=False)
    project.conn.execute('BEGIN')
    destination = Path(destination)
    destination.mkdir(parents=True,exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix='Lannotex-partial-',dir=destination))
    summary = {'included':0,'unlabeled':0,'unlabeled_included':0,'excluded':0,'skipped':0,
               'unsupported_annotations':0,'errors':[],'warnings':[],'format':format_name}
    try:
        label_rows = project.labels()
        labels = [r['name'] for r in label_rows]
        known = frozenset(labels)
        atomic_text(output/'classes.json',json.dumps(labels,indent=2))
        yolo_seg = format_name == 'YOLO segments'
        yolo = format_name == 'YOLO boxes' or yolo_seg
        coco = format_name == 'COCO JSON'
        voc = format_name == 'Pascal VOC'
        native = format_name == 'Native JSONL'
        detection = yolo or coco or voc
        split = bool(split) and yolo
        if native:
            # classes.json keeps its plain list of names; colours travel beside it.
            atomic_text(output/'labels.json',json.dumps([{'name':r['name'],'color':r['color']} for r in label_rows],indent=2))
        if yolo:
            for folder in ('images','labels'):
                for part in (SPLITS if split else ('',)): (output/folder/part).mkdir(parents=True)
        if coco: (output/'images').mkdir()
        if voc:
            for folder in ('Annotations','JPEGImages','ImageSets/Main'): (output/folder).mkdir(parents=True)

        def note(key, text):
            if len(summary[key])<100: summary[key].append(text)

        def plan(row, count=True):
            """(annotations, negative) when the image belongs in this export; otherwise None."""
            annotations = project.load_annotations(row['id'])
            negative = row['status']=='empty'
            problems = image_problems(project,row,annotations,known)
            # A backup must not drop annotations because the picture moved or an edit is in progress.
            soft = [p for p in problems if native and p in (MISSING_SOURCE,OPEN_DRAFT)]
            hard = [p for p in problems if p not in soft]
            if hard:
                if count:
                    summary['skipped'] += 1; note('errors',f"{row['path']}: {'; '.join(hard)}")
                return None
            if detection and row['status']=='new':
                # An image with no label is read as "no objects"; never-annotated images would become false negatives.
                if count: summary['unlabeled'] += 1
                return None
            if detection and not negative and not any(a.kind in SHAPES for a in annotations):
                # Only image classes, which a detection format cannot hold: also not a background image.
                if count: summary['excluded'] += 1
                return None
            if count and soft: note('warnings',f"{row['path']}: {'; '.join(soft)}")
            return annotations, negative

        assignment, rebalanced = {}, set()
        if split:
            eligible = []
            for row in project.conn.execute('SELECT * FROM images ORDER BY id').fetchall():
                if cancel.is_set(): break
                if plan(row,count=False) is not None: eligible.append(row['id'])
            assignment, moved = assign_splits(eligible,seed)
            rebalanced = set(moved)
            summary['seed'] = seed; summary['rebalanced'] = []
            if len(eligible)==1: note('warnings','Only one image can be exported, so it is in train and val is empty.')
        members = {name: [] for name in SPLITS}
        columns = [f'class:{name}' if name in CSV_COLUMNS else name for name in labels]
        # Spool COCO arrays to disk, rather than keeping all annotations in RAM.
        with (output/'images.jsonl').open('w',encoding='utf-8') as ims, (output/'annotations.jsonl').open('w',encoding='utf-8') as anns, (output/'classification.csv').open('w',encoding='utf-8',newline='') as csvfile:
            writer = csv.writer(csvfile); writer.writerow([*CSV_COLUMNS,*columns])
            total = project.query(count=True); aid = 0
            for position,row in enumerate(project.conn.execute('SELECT * FROM images ORDER BY id').fetchall(),1):
                if cancel.is_set():
                    summary['cancelled'] = True; break
                if position%32==0: progress(round(position/max(1,total)*100),f'Exporting {position:,} / {total:,}')
                planned = plan(row)
                if planned is None: continue
                annotations, negative = planned
                name = f"{row['id']:08d}_{safe_stem(row['path'])}"
                source_path = project.resolve(row['path'])
                source = str(source_path)
                suffix = source_path.suffix.lower()
                image = {'id':row['id'],'file_name':source,'width':row['width'],'height':row['height']}
                part = assignment.get(row['id'],'train') if split else ''
                written = []
                try:
                    if format_name == 'Labelme JSON':
                        written.append(output/(name+'.json'))
                        atomic_text(written[-1],json.dumps(labelme_data(source,row['width'],row['height'],annotations,negative),indent=2))
                    elif yolo:
                        line = yolo_segment_line if yolo_seg else yolo_line
                        lines = [line(a,labels.index(a.label)) for a in annotations if a.kind in SHAPES]
                        written.append(output/'images'/part/(name+suffix))
                        place_image(source_path, written[-1], link)
                        written.append(output/'labels'/part/(name+'.txt'))
                        atomic_text(written[-1],'\n'.join(lines)+ ('\n' if lines else ''))
                    elif voc:
                        written.append(output/'JPEGImages'/(name+suffix))
                        place_image(source_path, written[-1], link)
                        written.append(output/'Annotations'/(name+'.xml'))
                        atomic_text(written[-1],voc_xml(name+suffix,row['width'],row['height'],annotations,
                                                        depth=image_depth(source_path)))
                    elif coco:
                        written.append(output/'images'/(name+suffix))
                        place_image(source_path, written[-1], link)
                except OSError as error:
                    # One unwritable file must not cost the rest of the export.
                    for path in written: path.unlink(missing_ok=True)
                    summary['skipped'] += 1; note('errors',f"{row['path']}: {error.strerror or error}")
                    continue
                summary['included'] += 1
                if row['status']=='new': summary['unlabeled_included'] += 1
                if coco:
                    # COCO file_name is resolved against the dataset's images folder, never absolute.
                    ims.write(json.dumps({**image,'file_name':name+suffix})+'\n')
                    for ann in coco_record(image,annotations,labels)['annotations']:
                        aid += 1; ann['id']=aid; anns.write(json.dumps(ann)+'\n')
                else:
                    ims.write(json.dumps(image)+'\n')
                if yolo or voc: members[part or 'train'].append(name)
                if row['id'] in rebalanced: summary['rebalanced'].append(name+suffix)
                if detection: summary['unsupported_annotations'] += sum(a.kind=='classification' for a in annotations)
                if native:
                    anns.write(json.dumps({'image':image,'status':row['status'],'annotations':[a.to_dict() for a in annotations]})+'\n')
                classes = {a.label for a in annotations if a.kind=='classification'}
                writer.writerow([row['id'],source,row['status'],*[int(label in classes) for label in labels]])
                if format_name=='Classification CSV': summary['unsupported_annotations'] += sum(a.kind!='classification' for a in annotations)
        if format_name == 'COCO JSON' and not summary.get('cancelled'):
            with (output/'coco.json').open('w',encoding='utf-8') as stream:
                stream.write('{"images":[')
                for filename,sep in [('images.jsonl','],"annotations":['),('annotations.jsonl','],"categories":')]:
                    first = True
                    with (output/filename).open(encoding='utf-8') as lines:
                        for line in lines:
                            if not first: stream.write(',')
                            stream.write(line.strip()); first=False
                    stream.write(sep)
                stream.write(json.dumps([{'id':i+1,'name':s} for i,s in enumerate(labels)])+'}')
        if voc and not summary.get('cancelled'):
            atomic_text(output/'ImageSets'/'Main'/'default.txt','\n'.join(members['train'])+'\n')
        if split: summary['split'] = {name: len(members[name]) for name in SPLITS}
        policy = ('Hard-linked into the export where possible, otherwise copied' if link else 'Copied into the export') \
            if detection else 'Referenced, not copied'
        atomic_text(output/'manifest.json',json.dumps({'version':__version__,'format_version':1,'editable_local_export':True,'image_policy':policy,'summary':summary},indent=2))
        if not summary.get('cancelled'):
            final = destination/('Lannotex-export-'+uuid.uuid4().hex[:8]); output.rename(final); output=final
            if yolo: atomic_text(output/'data.yaml', yolo_data_yaml(output.resolve(), labels, split))
        summary['path'] = str(output)
        return summary
    except BaseException:
        # A cancelled export is kept and reported; one that failed outright leaves nothing behind.
        shutil.rmtree(output, ignore_errors=True)
        raise
    finally:
        project.conn.rollback(); project.close()


_VALIDATION_WARNINGS = frozenset({
    OPEN_DRAFT,
    'Box must have positive size inside the image',
    'Polygon has duplicate vertices or zero area',
    'Polygon edges intersect',
})


def analyze(root, cancel, progress, *, validation=False):
    """Build the normal report, optionally counting every finding for CI validation."""
    project=Project(root,create=False)
    result={'total':0,'labeled':0,'unlabeled':0,'negative':0,'boxes':0,'polygons':0,'classes':0,'distribution':{},
            'problems':[],'problems_truncated':0,'cancelled':False}
    errors, first_error, warnings = 0, None, Counter()
    try:
        labels=frozenset(r['name'] for r in project.labels())
        result['drafts']=project.conn.execute('SELECT COUNT(*) FROM drafts').fetchone()[0]
        for row in project.conn.execute('SELECT * FROM images').fetchall():
            if cancel.is_set():
                result['cancelled']=True; break
            result['total']+=1
            result[{'new':'unlabeled','done':'labeled','empty':'negative'}[row['status']]]+=1
            annotations=project.load_annotations(row['id'])
            problems=image_problems(project,row,annotations,labels)
            for a in annotations:
                result[{'box':'boxes','polygon':'polygons','classification':'classes'}.get(a.kind,'classes')]+=1
                result['distribution'][a.label]=result['distribution'].get(a.label,0)+1
            if problems:
                if len(result['problems'])<200: result['problems'].append(f"{row['path']}: {'; '.join(problems)}")
                else: result['problems_truncated']+=1
            if validation:
                for problem in problems:
                    if problem in _VALIDATION_WARNINGS:
                        warnings[problem] += 1
                    else:
                        errors += 1
                        if first_error is None:
                            first_error = f"{row['path']}: {problem}"
        if validation:
            if result['unlabeled']:
                warnings['Unannotated images'] = result['unlabeled']
            orphaned = project.conn.execute(
                'SELECT COUNT(*) FROM drafts LEFT JOIN images ON drafts.image_id=images.id WHERE images.id IS NULL'
            ).fetchone()[0]
            if orphaned:
                warnings['Orphaned recovery drafts'] = orphaned
            result['validation'] = {'errors': errors, 'first_error': first_error, 'warnings': dict(warnings)}
        return result
    finally: project.close()
