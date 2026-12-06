"""Reload poll for pages that still refresh the whole document.

The chat page does not use this. It patches its transcript in place
so a typed message survives a reply (#1763). Workflow and designs
keep the reload until they share that fragment.
"""
from __future__ import annotations

POLL_FAST_MS = 600
POLL_SLOW_MS = 3000
RELOAD_SCRIPT = (
    "<script>(function(){var seq=__SEQ__,wait=" + str(POLL_FAST_MS) + ";"
    "function tick(){fetch('__STATE__',{credentials:'same-origin',cache:'no-store'})"
    ".then(function(r){return r.ok?r.json():null;}).then(function(s){"
    "if(s&&(s.seq!==seq||!s.pending)){location.reload();return;}"
    "wait=Math.min(wait*1.5," + str(POLL_SLOW_MS) + ");setTimeout(tick,wait);})"
    ".catch(function(){setTimeout(tick," + str(POLL_SLOW_MS) + ");});}"
    "function reload(){location.reload();}"
    "try{var es=new EventSource('/api/v1/events?since=__EVSEQ__');"
    "es.addEventListener('chat',reload);es.addEventListener('update',reload);"
    "es.addEventListener('resync',reload);}catch(e){}"
    "setTimeout(tick,wait);})();</script>")


def reload_poll_script(seq, state_path, event_seq=None):
    """Reload the page when ``state_path`` reports a new seq or a finished turn.

    ``seq`` is the transcript's seq. The event stream has its own counter,
    so it starts from ``event_seq`` (the stream's seq when the page was
    built): only an event after this page was rendered reloads it.
    """
    if event_seq is None:
        from .api_v1 import current_seq
        event_seq = current_seq()
    return (RELOAD_SCRIPT.replace("__STATE__", state_path)
            .replace("__SEQ__", str(int(seq))).replace("__EVSEQ__", str(int(event_seq))))
