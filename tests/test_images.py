"""Decoding, sizes and thumbnails: what the app records about a file must match what it shows."""
import os

os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
import threading
import time

import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication

from lannotex import workers
from lannotex.storage import Project
from lannotex.thumbnails import Thumbnails, make_thumbnail, prune, thumbnail_file
from lannotex.workers import FORMATS, decode, display_size, import_images, stored_size, to_rgb


@pytest.fixture(scope='module')
def qt():
    return QApplication.instance() or QApplication([])


def oriented(folder,suffix,orientation,size=(60,20)):
    image=Image.new('RGB',size,'#c04020'); exif=image.getexif(); exif[274]=orientation
    path=folder/f'o{orientation}{suffix}'
    try: image.save(path,exif=exif)
    except (TypeError,ValueError,OSError): image.save(path)      # a format with no EXIF support
    return path


@pytest.mark.parametrize('suffix',sorted(FORMATS))
@pytest.mark.parametrize('orientation',range(1,9))
def test_stored_size_matches_what_is_displayed(tmp_path,qt,suffix,orientation):
    path=oriented(tmp_path,suffix,orientation)
    shown=decode(path)
    assert stored_size(path)==(shown.width(),shown.height())
    with Image.open(path) as image: assert display_size(image)==stored_size(path)


def test_import_records_the_displayed_size_of_a_rotated_tiff(tmp_path,qt):
    root=tmp_path/'project'; Project(root).close()
    for suffix in ('.tif','.jpg'): oriented(root,suffix,6,(600,200))
    result=import_images(root,[root],threading.Event(),lambda *a:None)
    assert result['added']==2 and not result['errors']
    p=Project(root,create=False); sizes={(r['width'],r['height']) for r in p.images()}; p.close()
    assert sizes=={(200,600)}


def test_pixel_limit_is_raised_and_oversize_is_explained(tmp_path,qt,monkeypatch):
    assert Image.MAX_IMAGE_PIXELS==workers.MAX_PIXELS>=2_000_000_000
    import lannotex.thumbnails
    import lannotex.tiles  # noqa: F401  both rely on workers having set it
    assert Image.MAX_IMAGE_PIXELS==workers.MAX_PIXELS
    path=tmp_path/'big.png'; Image.new('L',(400,300)).save(path)
    monkeypatch.setattr(Image,'MAX_IMAGE_PIXELS',1000)       # stand-in for a file beyond the real limit
    with pytest.raises(ValueError,match='too large'): decode(path)
    root=tmp_path/'project'; Project(root).close()
    result=import_images(root,[path],threading.Event(),lambda *a:None)
    assert result['added']==0 and 'too large' in result['errors'][0] and 'bomb' not in result['errors'][0].lower()
    from lannotex.tiles import Pyramid
    with pytest.raises(ValueError,match='too large'):
        Pyramid(path,400,300,tmp_path/'cache').build(threading.Event(),lambda *a:None)


def ramp(mode,scale):
    image=Image.new(mode,(256,4))
    image.putdata([x*scale for _ in range(4) for x in range(256)])
    return image

@pytest.mark.parametrize('mode,scale',[('F',1/255),('F',1000.),('I',70000),('I;16',257)])
def test_high_depth_images_are_stretched_not_clipped(mode,scale):
    shown=to_rgb(ramp(mode,scale))
    assert shown.mode=='RGB'
    left,middle,right=(shown.getpixel((x,1))[0] for x in (0,128,255))
    assert left<=2 and 120<=middle<=136 and right>=253


def test_thumbnails_of_16_bit_images_are_not_white(tmp_path,qt):
    path=tmp_path/'deep.png'; ramp('I;16',257).resize((256,128)).save(path)
    thumb=make_thumbnail(tmp_path/'cache',path)
    assert thumb.pixelColor(2,10).red()<40 and thumb.pixelColor(thumb.width()-3,10).red()>215


def test_truncated_jpeg_is_rejected_at_import(tmp_path,qt):
    root=tmp_path/'project'; Project(root).close()
    good=root/'good.jpg'; Image.effect_noise((800,600),40).convert('RGB').save(good,quality=90)
    data=good.read_bytes(); (root/'cut.jpg').write_bytes(data[:len(data)//2])
    (root/'padded.jpg').write_bytes(data+b'\0'*512)           # trailing bytes after the end marker are fine
    result=import_images(root,[root],threading.Event(),lambda *a:None)
    assert result['added']==2 and len(result['errors'])==1
    assert result['errors'][0].startswith('cut.jpg') and 'truncated' in result['errors'][0]


def test_corrupt_cached_thumbnail_is_regenerated(tmp_path,qt):
    path=tmp_path/'a.png'; Image.new('RGB',(300,200),'#ff0000').save(path)
    folder=tmp_path/'cache'; make_thumbnail(folder,path)
    cached=thumbnail_file(folder,path); cached.write_bytes(b'')
    again=make_thumbnail(folder,path)
    assert again.width()==128 and cached.stat().st_size>0


def wait_for(qt,predicate,timeout=8):
    deadline=time.monotonic()+timeout
    while not predicate() and time.monotonic()<deadline: qt.processEvents(); time.sleep(.01)
    assert predicate()

def test_thumbnail_memory_follows_the_file_on_disk(tmp_path,qt):
    thumbs=Thumbnails(folder=tmp_path/'cache'); ready=[]; thumbs.ready.connect(ready.append)
    path=tmp_path/'later.png'
    assert thumbs.get(path) is None and not thumbs.pending    # not there yet: nothing remembered
    Image.new('RGB',(300,200),'#ff0000').save(path)
    assert thumbs.get(path) is None
    wait_for(qt,lambda:ready==[str(path)])
    first=thumbs.get(path); assert first is not None
    assert first.pixmap(64,64).toImage().pixelColor(10,10).red()>200
    Image.new('RGB',(200,300),'#0000ff').save(path); os.utime(path,ns=(1,10**18))   # replaced on disk
    assert thumbs.get(path) is None
    wait_for(qt,lambda:len(ready)==2)
    assert thumbs.get(path).pixmap(64,64).toImage().pixelColor(10,10).blue()>200
    bad=tmp_path/'bad.png'; bad.write_bytes(b'not an image')
    assert thumbs.get(bad) is None; wait_for(qt,lambda:len(ready)==3)
    assert thumbs.get(bad) is None and not thumbs.pending     # remembered: no decode loop on every repaint
    thumbs.pool.waitForDone(5000)


def test_thumbnail_prune_survives_a_vanishing_file(tmp_path,monkeypatch):
    folder=tmp_path/'cache'/'ab'; folder.mkdir(parents=True)
    (folder/'keep.jpg').write_bytes(b'x'*100); (folder/'gone.jpg').write_bytes(b'x'*100)
    from pathlib import Path
    real=Path.stat
    def stat(self,*a,**k):
        if self.name=='gone.jpg': raise FileNotFoundError(self)
        return real(self,*a,**k)
    monkeypatch.setattr(Path,'stat',stat)
    assert prune(tmp_path/'cache',10**9)==100


def test_rotated_tiff_sizes_are_repaired_once_and_reimport_refreshes_a_replaced_file(tmp_path):
    from PIL import Image

    from lannotex.storage import Project
    from lannotex.workers import repair_tiff_sizes, stored_size
    picture = tmp_path / "scan.tif"
    exif = Image.Exif(); exif[274] = 6
    Image.new("RGB", (60, 20), "red").save(picture, exif=exif)
    right = stored_size(picture)
    project = Project(tmp_path)
    project.add_batch([(project.reference(picture), right[1], right[0])])  # as 0.4 stored it
    assert repair_tiff_sizes(project) == 1
    row = project.images()[0]
    assert (row["width"], row["height"]) == right
    assert repair_tiff_sizes(project) == 0 and project.setting("tiff_sizes_checked")
    assert project.add_batch([(project.reference(picture), 400, 300)]) == 0  # replaced in place
    row = project.images()[0]
    assert (row["width"], row["height"]) == (400, 300)
    project.close()
