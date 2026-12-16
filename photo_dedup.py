"""Keep one photo per board state: the last one before the writing is erased or the slide changes.

Writing on a board and builds on a slide only add to what is there, until it is all wiped or replaced.
So the last photo before that wipe holds everything written since the previous one, and the photos
in between are parts of it. Each new photo is compared with the photo standing for the current board:

  same writing (only a person or a busy corner moved)  -> the new photo is removed
  writing added, nothing taken away                   -> the new photo replaces the older one
  writing taken away (erased, next slide, camera)     -> the older photo is final; a new board starts

A photo where the person hides writing that the replaced photo showed is held as well, until a later
photo of the same board shows that part again. Uncertain cases (unreadable files) keep the photo.
"""
import json
from pathlib import Path
import sys

PROJECT_DEPS = Path(__file__).resolve().parent / '.deps'
if PROJECT_DEPS.is_dir():
    sys.path.append(str(PROJECT_DEPS))


class PhotoDeduplicator:
    PREVIEW_WIDTH = 240
    # Sizes below are for photos shrunk to WIDTH pixels; measured on 1080p lecture videos.
    WIDTH = 720
    CHANGE = 20            # a pixel changed when a colour channel moved more than this (JPEG noise stays below)
    INK = 18               # a pixel is writing when it stands out this much from the board around it
    VOLATILE_DECAY = 0.9   # per photo; a pixel changing in most photos (a speaker inset, a clock) is ignored
    VOLATILE_LEVEL = 5.0
    ERASED = 0.03          # share of the writing gone that ends a board (erased, slide changed)
    HIDDEN = 0.05          # share of the writing hidden behind the person that keeps the older photo too
    GONE = 0.5             # share of the writing missing anywhere (even behind a 'person'): a new slide or board
    GONE_FIRST = 0.25      # the same, for the first photo of a board, whose writing is not confirmed by a second

    def __init__(self, log_path, preview_dir=None):
        """preview_dir: where to keep a small picture of every decision (added writing in red, erased in blue,
        the person and busy corners in grey) and decisions.jsonl, for the progress screen."""
        self.log_path = Path(log_path)
        self.preview_dir = Path(preview_dir) if preview_dir else None
        self.current = None    # {'path', 'small', 'first', 'start'}: the photo standing for the board now
        self.held = None       # an older photo of the same board showing writing the current one hides
        self.last_small = None
        self.volatile = None
        self.kept = self.removed = 0
        self.events = []       # (file, kept, reason) since the caller last read them
        try:
            import cv2
            import numpy
            self.cv2, self.np = cv2, numpy
            self.error = None
        except ImportError as exc:
            self.cv2 = self.np = None
            self.error = f'OpenCV가 없어 사진을 모두 남깁니다: {exc}'

    @property
    def previous_name(self):
        return self.current['path'].name if self.current else None

    def process(self, path, final=False):
        """Sort a new photo; returns True when this photo was removed. An older photo may be removed
        instead, when this one shows the same board with more written on it."""
        path = Path(path)
        if self.cv2 is None:
            self.kept += 1
            return False
        cv, np = self.cv2, self.np
        try:
            image = cv.imdecode(np.fromfile(str(path), dtype=np.uint8), cv.IMREAD_COLOR)
            if image is None:
                raise ValueError('사진을 읽을 수 없습니다.')
            small = self.shrink(image)
            self.track_volatile(small)
            current = self.current
            if current is None or current['small'].shape != small.shape:
                self.start_board(path, small, image, '첫 사진' if current is None else '크기가 다른 사진')
                return False
            seen = self.compare(current['small'], small, current['confirmed'])
            confirmed = self.confirm(current['confirmed'], seen)
            if seen['same'] and self.held and self.release_held(path, seen):
                # the person stepped away: this photo shows the whole board, the current one did not
                self.drop(current, path.name, '같은 판서를 가리지 않고 찍은 사진이 뒤에 있음')
                self.current = dict(current, path=path, small=small, confirmed=confirmed)
                self.write_episode(path, current)
                self.kept += 1
                self.preview(path.name, image, seen, True, '가렸던 판서가 다시 보임')
                return False
            if seen['same']:
                current['confirmed'] = confirmed
                self.log_duplicate(path, current['path'], seen)
                self.preview(path.name, image, seen, False, '판서는 같고 사람만 움직임' if seen['masked'] else '판서가 같음',
                             current['path'].name)
                path.unlink()
                self.removed += 1
                return True
            if seen['erased'] > self.ERASED or seen['gone'] > (self.GONE if current['confirmed'] is not None else self.GONE_FIRST):
                if self.held:
                    self.note(self.held['path'].name, True, '사람이 가린 판서가 있어 함께 남김')
                self.held = None
                self.start_board(path, small, image, '판서가 지워지거나 바뀌어 앞 사진을 남김', seen)
                return False
            # Writing was only added: this photo stands for the board from now on.
            replaced = current
            self.release_held(path, seen)
            if seen['hidden'] > self.HIDDEN and not self.held:
                # it shows writing this photo hides: keep it until a later photo shows that writing again
                self.held = dict(replaced, confirmed=replaced['confirmed'] if replaced['confirmed'] is not None else seen['ink_before'])
                self.note(replaced['path'].name, True, '사람이 가린 판서가 있어 일단 남겨 둠')
            else:  # nothing hidden, or the held older photo already shows what is hidden
                self.drop(replaced, path.name, '뒤 사진에 이 판서가 모두 들어 있음')
            self.current = {'path': path, 'small': small, 'first': replaced['first'], 'start': replaced['start'], 'confirmed': confirmed}
            self.write_episode(path, replaced)
            self.kept += 1
            self.preview(path.name, image, seen, True, '판서가 이어짐')
            return False
        except (OSError, ValueError, cv.error) as exc:
            self.error = f'사진을 비교하지 못해 남김: {exc}'
            self.current = self.held = None
            self.kept += 1
            self.note(path.name, True, '비교 실패')
            return False

    def release_held(self, path, seen):
        """Remove the held photo once a later photo shows all the writing it was kept for."""
        if not self.held:
            return False
        cv = self.cv2
        wanted = cv.bitwise_and(self.held['confirmed'], cv.bitwise_not(seen['busy']))
        missing = cv.bitwise_and(wanted, cv.bitwise_not(cv.dilate(seen['ink_after'], self.np.ones((5, 5), self.np.uint8))))
        if cv.countNonZero(missing) <= self.HIDDEN * max(1, cv.countNonZero(wanted)):
            self.drop(self.held, path.name, '가렸던 판서가 뒤 사진에 다시 보임')
            self.held = None
            return True
        return False

    def take_events(self):
        events, self.events = self.events, []
        return events

    def start_board(self, path, small, image, reason, seen=None):
        self.current = {'path': path, 'small': small, 'first': path.name, 'start': None, 'confirmed': None}
        self.kept += 1
        self.preview(path.name, image, seen, True, reason)

    def drop(self, entry, by, reason):
        """Remove an older photo that a later one of the same board replaces."""
        entry['path'].unlink(missing_ok=True)
        entry['path'].with_suffix('.time.json').unlink(missing_ok=True)
        entry['path'].with_suffix('.episode.json').unlink(missing_ok=True)
        self.kept -= 1
        self.removed += 1
        self.log_duplicate(entry['path'], None, None, replaced_by=by)
        self.note(entry['path'].name, False, reason, by)

    def write_episode(self, path, replaced):
        """Remember when this board started, so the photo is matched with the speech from that time."""
        start = replaced['start']
        if start is None:
            try:
                start = float(json.loads(replaced['path'].with_suffix('.time.json').read_text(encoding='utf-8'))['start'])
            except (OSError, ValueError, KeyError, TypeError):
                start = None
        self.current['start'] = start
        try:
            path.with_suffix('.episode.json').write_text(json.dumps({'first': replaced['first'], 'start': start}), encoding='utf-8')
        except OSError:
            pass

    def log_duplicate(self, path, matches, seen, replaced_by=None):
        record = {'file': Path(path).name, 'matches': matches.name if matches else None}
        if replaced_by:
            record['replaced_by'] = replaced_by
        if seen:
            record.update(changed_ratio=round(seen['ratio'], 8), masked=round(seen['masked'], 4))
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open('a', encoding='utf-8') as log:
            log.write(json.dumps(record, ensure_ascii=False) + '\n')

    def shrink(self, image):
        if image.shape[1] > self.WIDTH:
            scale = self.WIDTH / image.shape[1]
            return self.cv2.resize(image, None, fx=scale, fy=scale, interpolation=self.cv2.INTER_AREA)
        return image

    def track_volatile(self, small):
        """Count how often each pixel changes from one photo to the next. A speaker inset or a clock changes
        in nearly every photo; writing changes once. Pixels that keep changing are left out of comparisons."""
        cv, np = self.cv2, self.np
        if self.last_small is not None and self.last_small.shape == small.shape:
            changed = (cv.absdiff(self.last_small, small).max(axis=2) > self.CHANGE).astype(np.float32)
            self.volatile = changed if self.volatile is None else self.volatile * self.VOLATILE_DECAY + changed
        else:
            self.volatile = None
        self.last_small = small

    def volatile_mask(self, shape):
        cv, np = self.cv2, self.np
        if self.volatile is None or self.volatile.shape != shape:
            return np.zeros(shape, np.uint8)
        mask = (self.volatile >= self.VOLATILE_LEVEL).astype(np.uint8) * 255
        if cv.countNonZero(mask) > 0.4 * mask.size:  # the whole picture is restless (a moving camera): trust nothing
            return np.zeros(shape, np.uint8)
        return cv.dilate(mask, np.ones((9, 9), np.uint8))

    def ink(self, small):
        """Writing and print: pixels that stand out from the board around them, whatever the board colour."""
        cv = self.cv2
        gray = cv.cvtColor(small, cv.COLOR_BGR2GRAY)
        background = cv.medianBlur(gray, 31)
        return (cv.absdiff(gray, background) > self.INK).astype(self.np.uint8) * 255

    def person(self, changed, before=None, after=None):
        """A moving body changes a large, solid area; strokes are thin. Returns the mask over the person.

        A new slide or new lines of writing also change a large area, but the board behind the writing
        keeps its colour; a person replaces the board colour itself. So an area whose background (the
        colour around the strokes) stays the same in both photos is writing, not a person."""
        cv, np = self.cv2, self.np
        same_background = None
        if before is not None:
            same_background = cv.absdiff(cv.medianBlur(before, 31), cv.medianBlur(after, 31)).max(axis=2) < 30
        solid = cv.morphologyEx(changed, cv.MORPH_OPEN, cv.getStructuringElement(cv.MORPH_ELLIPSE, (11, 11)))
        blob = cv.morphologyEx(changed, cv.MORPH_CLOSE, cv.getStructuringElement(cv.MORPH_ELLIPSE, (31, 31)))
        count, labels, stats, _ = cv.connectedComponentsWithStats(blob, 8)
        body = np.zeros_like(changed)
        for i in range(1, count):
            if stats[i, cv.CC_STAT_AREA] < 0.004 * changed.size:
                continue
            part = labels == i
            if np.count_nonzero(solid[part]) < 0.002 * changed.size:
                continue
            if same_background is not None and same_background[part & (solid > 0)].mean() >= 0.5:
                continue  # the board behind it is unchanged: the writing itself changed, not a person
            body[part] = 255
        near = cv.dilate(solid, cv.getStructuringElement(cv.MORPH_ELLIPSE, (141, 141)))
        return cv.dilate(cv.bitwise_and(body, near), np.ones((15, 15), np.uint8))

    def confirm(self, confirmed, seen):
        """Writing seen in the same place in two photos of a board. Only this counts as writing a person can
        hide: the person's own clothes and hands also stand out from the board, but they do not stay put."""
        cv = self.cv2
        both = cv.bitwise_and(cv.bitwise_and(seen['ink_after'], cv.dilate(seen['ink_before'], self.np.ones((5, 5), self.np.uint8))),
                              cv.bitwise_not(seen['mask']))
        return both if confirmed is None else cv.bitwise_or(confirmed, both)

    def compare(self, before, after, confirmed=None):
        cv, np = self.cv2, self.np
        changed = ((cv.absdiff(before, after).max(axis=2) > self.CHANGE).astype(np.uint8)) * 255
        busy = self.volatile_mask(changed.shape)
        person = cv.bitwise_and(self.person(changed, before, after), cv.bitwise_not(busy))
        ignore = cv.bitwise_or(person, busy)
        if cv.countNonZero(person) > 0.5 * person.size:  # a person filling the photo leaves too little to judge
            ignore = busy
            person[:] = 0
        rest = cv.bitwise_and(changed, cv.bitwise_not(ignore))
        count, _, stats, _ = cv.connectedComponentsWithStats(rest, 8)
        largest = int(stats[1:, cv.CC_STAT_AREA].max()) if count > 1 else 0
        free = max(1, rest.size - cv.countNonZero(ignore))
        ratio = cv.countNonZero(rest) / free
        masked = cv.countNonZero(ignore) / ignore.size
        grow = np.ones((5, 5), np.uint8)
        ink_before, ink_after = self.ink(before), self.ink(after)
        seen = {'changed': rest, 'mask': ignore, 'ratio': ratio, 'masked': masked, 'erased': 0.0, 'hidden': 0.0,
                'added': None, 'removed': None, 'ink_before': ink_before, 'ink_after': ink_after, 'busy': busy, 'gone': 0.0,
                'same': masked <= 0.5 and ratio <= 0.0008 and largest <= 12}
        # writing missing from the new photo anywhere, the 'person' included: a new slide changes so much
        # that it looks like one big person, but then nearly all the writing is gone
        known = cv.bitwise_and(confirmed if confirmed is not None else ink_before, cv.bitwise_not(busy))
        gone = cv.bitwise_and(known, cv.bitwise_not(cv.dilate(ink_after, grow)))
        seen['gone'] = cv.countNonZero(gone) / max(1, cv.countNonZero(known))
        if confirmed is not None:  # confirmed writing that the person now stands in front of
            hidden = cv.bitwise_and(cv.bitwise_and(confirmed, person), cv.bitwise_not(cv.dilate(ink_after, grow)))
            seen['hidden'] = cv.countNonZero(hidden) / max(1, cv.countNonZero(cv.bitwise_and(confirmed, cv.bitwise_not(busy))))
        if seen['same']:
            return seen
        where = cv.dilate(rest, grow)
        visible = cv.bitwise_not(ignore)
        writing = cv.countNonZero(cv.bitwise_and(ink_before, visible))
        removed = cv.bitwise_and(cv.bitwise_and(ink_before, cv.bitwise_not(cv.dilate(ink_after, grow))), where)
        removed = cv.bitwise_and(removed, visible)
        added = cv.bitwise_and(cv.bitwise_and(ink_after, cv.bitwise_not(cv.dilate(ink_before, grow))), where)
        # A board with almost no writing yet: any change there counts as a change of scene only if large.
        seen['erased'] = cv.countNonZero(removed) / max(writing, 0.002 * removed.size)
        seen.update(added=added, removed=removed)
        return seen

    def preview(self, name, image, seen, kept, reason, matches=None):
        """Save a small copy of the photo with what the comparison saw drawn on it, and the decision."""
        if not self.preview_dir:
            self.events.append((name, kept, reason))
            return
        cv, np = self.cv2, self.np
        try:
            self.preview_dir.mkdir(parents=True, exist_ok=True)
            scale = self.PREVIEW_WIDTH / image.shape[1]
            small = cv.resize(image, None, fx=scale, fy=scale, interpolation=cv.INTER_AREA)
            size = (small.shape[1], small.shape[0])
            if seen:
                if seen['mask'] is not None:  # the person and busy corners set aside: greyed out
                    mask = cv.resize(seen['mask'], size, interpolation=cv.INTER_AREA) > 60
                    small[mask] = (small[mask] * 0.35 + 70).astype(np.uint8)
                for key, colour in (('changed', (40, 40, 235)), ('removed', (235, 120, 40))):
                    layer = seen.get(key) if key != 'changed' else (seen['added'] if seen.get('added') is not None else seen['changed'])
                    if layer is None:
                        continue
                    grow = max(1, round(layer.shape[1] / self.PREVIEW_WIDTH))
                    layer = cv.dilate(layer, np.ones((grow, grow), np.uint8))
                    layer = cv.resize(layer, size, interpolation=cv.INTER_AREA) > 40
                    small[layer] = colour
            ok, data = cv.imencode('.jpg', small, [cv.IMWRITE_JPEG_QUALITY, 80])
            if ok:
                (self.preview_dir / name).write_bytes(data.tobytes())
        except (OSError, cv.error):
            pass
        self.note(name, kept, reason, matches)

    def note(self, name, kept, reason, matches=None):
        """Record a decision; a later record for the same photo (replaced, held) supersedes the earlier one."""
        self.events.append((name, kept, reason))
        if not self.preview_dir:
            return
        try:
            self.preview_dir.mkdir(parents=True, exist_ok=True)
            with (self.preview_dir / 'decisions.jsonl').open('a', encoding='utf-8') as log:
                log.write(json.dumps({'file': name, 'kept': kept, 'matches': matches, 'reason': reason}, ensure_ascii=False) + '\n')
        except OSError:
            pass

    def write_status(self, path):
        path = Path(path)
        temporary = path.with_name(path.name + '.tmp')
        temporary.write_text(json.dumps({'kept': self.kept, 'removed': self.removed, 'error': self.error}, ensure_ascii=False), encoding='utf-8')
        temporary.replace(path)
