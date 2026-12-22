"""The "Media" panel as a standalone widget.

Lists every image and stored clip (video or audio) in the open project, with a
thumbnail, its filename, its media type (Image / Video / Audio), and how many
segments reference it in the plan. It owns only the rendering of that table;
*which* files exist (and their usage counts) is resolved in ``app.py`` from
the project folder + plan and passed in via ``set_items`` — same split as
RenderQueueTab.

The "only rebuild when the list actually changed" check lives here, so the
short timer that keeps this panel live stays cheap while idle without app.py
tracking any signature state.

Video and audio rows are drag sources: dragging one onto a Load-tab uploader
(see SegmentTab's drop zones) or straight onto a timeline block reuses the
already-stored clip for that segment instead of uploading it again — the drag
carries the kind + filename as a JSON payload (app.py checks it against the
target track; a video dropped on an audio segment has its sound extracted).
"""

import json

from nicegui import ui


def _clip_drag_js(kind: str, name: str) -> str:
    """JS for a video/audio row's ``dragstart``: put the clip on the drag with a
    small JSON payload (kind + filename) so the Load tab's drop zones can point
    a segment at the file already stored in clips/ — no re-upload needed."""
    return (
        '(e) => {'
        f"  e.dataTransfer.setData('text/plain', JSON.stringify({{kind: {json.dumps(kind)}, name: {json.dumps(name)}}}));"
        "  e.dataTransfer.effectAllowed = 'copy';"
        '}'
    )


class MediaTab:
    """A thumbnail / filename / type / usage-count table of the project's media files."""

    def __init__(self) -> None:
        self._last_signature = None

        with ui.column().classes('gap-2 w-full').style(
            'height: 100%; overflow-y: hidden; padding: 10px'
        ):
            self.count_label = ui.label('').classes('text-caption text-grey')
            # Header row — the fixed column widths below are shared with the
            # data rows so the columns line up.
            with ui.row().classes('items-center w-full gap-2').style(
                'padding: 6px 10px; border-bottom: 1px solid #34343c'
            ):
                ui.label('Thumbnail').classes('text-caption text-grey').style('width: 72px')
                # flex + min-width:0 lets this column shrink so long filenames
                # ellipsis instead of pushing the other columns off-screen.
                ui.label('File').classes('text-caption text-grey').style(
                    'flex: 1; min-width: 0; overflow: hidden; '
                    'text-overflow: ellipsis; white-space: nowrap'
                )
                ui.label('Type').classes('text-caption text-grey').style(
                    'width: 56px; text-align: right'
                )
                ui.label('Segments using it').classes(
                    'text-caption text-grey'
                ).style('width: 130px; text-align: right')
            self.media_box = ui.column().classes('w-full gap-1').style('height: 100%; overflow-y: auto;');

    def set_items(self, items) -> None:
        """Render ``items`` (a list of dicts with kind / name / url / uses).

        Only touches the DOM when the list actually changed, so calling this on
        every timer tick is cheap while nothing new has been saved.
        """
        signature = tuple((i['kind'], i['name'], i['uses']) for i in items)
        if signature == self._last_signature:
            return
        self._last_signature = signature

        self.media_box.clear()
        with self.media_box:
            for item in items:
                kind, url, uses = item['kind'], item['url'], item['uses']
                with ui.row().classes('items-center w-full gap-2').style(
                    'padding: 6px 10px; background:#232328; border-radius: 6px'
                ) as row:
                    if kind == 'image':
                        ui.image(url).style(
                            'width:72px; height:40px; object-fit:cover; '
                            'border-radius:4px; background:#111'
                        )
                    elif kind == 'audio':
                        # No thumbnail for sound files — a music-note glyph keeps
                        # the column aligned with image/video rows.
                        ui.html(
                            '<div style="width:72px;height:40px;display:flex;'
                            'align-items:center;justify-content:center;font-size:18px;'
                            'border-radius:4px;background:#111">&#9835;</div>'
                        )
                    else:
                        # preload="metadata" makes the browser fetch just enough to
                        # paint the first frame as a thumbnail — no full clip download.
                        # draggable="false" keeps the <video>'s native drag (which
                        # would carry the media URL) from hijacking the row's own
                        # drag-to-reuse gesture below.
                        ui.html(
                            f'<video src="{url}" preload="metadata" muted playsinline '
                            f'draggable="false" '
                            f'style="width:72px;height:40px;object-fit:cover;'
                            f'border-radius:4px;background:#111"></video>'
                        )
                    ui.label(item['name']).classes('text-body2').style(
                        'flex: 1; min-width: 0; overflow: hidden; '
                        'text-overflow: ellipsis; white-space: nowrap'
                    ).tooltip(item['name'])
                    ui.label({'image': 'Image', 'audio': 'Audio'}.get(kind, 'Video')).classes(
                        'text-body2'
                    ).style('width: 56px; text-align: right')
                    uses_label = (
                        f'{uses} segment{"s" if uses != 1 else ""}'
                        if uses else 'unused'
                    )
                    # Unused files are likely orphans — dim them so they stand out.
                    color = '' if uses else '; color:#9e9ea7'
                    ui.label(uses_label).classes('text-caption').style(
                        f'width: 130px; text-align: right{color}'
                    )

                if kind in ('video', 'audio'):
                    # Make the row a drag source for the Load tab's uploaders
                    # (SegmentTab's drop zones) and timeline blocks; the grab
                    # cursor hints at it.
                    row.props('draggable')
                    row.on('dragstart', js_handler=_clip_drag_js(kind, item['name']))
                    row.style('cursor: grab')

        n_img = sum(1 for i in items if i['kind'] == 'image')
        n_aud = sum(1 for i in items if i['kind'] == 'audio')
        n_vid = len(items) - n_img - n_aud
        parts = [f'{n_img} image{"s" if n_img != 1 else ""}',
                 f'{n_vid} video{"s" if n_vid != 1 else ""}']
        if n_aud:
            parts.append(f'{n_aud} audio clip{"s" if n_aud != 1 else ""}')
        self.count_label.text = ', '.join(parts)
