"""The poll for a page that follows a running turn.

The chat page does not use this. It patches its transcript in place
so a typed message survives a reply (#1763). The design view does the
same through :func:`swap_poll_script`.
"""
from __future__ import annotations

import json

POLL_FAST_MS = 600
POLL_SLOW_MS = 3000

# Fetch the page as a reload would and swap only the listed regions, so
# anything outside them (a message box, its focus, the scroll position)
# stays put. A listed input keeps its value and takes only the new
# placeholder. The page is rendered while a turn is pending. The poll
# keeps the state whose page it last applied: a page fetch that fails or
# is not OK changes nothing and is tried again on the next tick, and the
# poll stops only once the finished state's page is in. A stream event
# fetches the page straight away.
SWAP_SCRIPT = (
    "<script>(function(){var seq=__SEQ__,pending=true,wait=" + str(POLL_FAST_MS) + ","
    "ids=__IDS__;"
    "function apply(html){var doc=new DOMParser().parseFromString(html,'text/html');"
    "ids.forEach(function(id){var next=doc.getElementById(id),cur=document.getElementById(id);"
    "if(!next||!cur){return;}"
    "if(cur.tagName==='INPUT'){cur.placeholder=next.placeholder;return;}"
    "cur.replaceWith(document.importNode(next,true));});}"
    "function pull(){return fetch('__PAGE__',{credentials:'same-origin',cache:'no-store'})"
    ".then(function(r){if(!r.ok){throw r.status;}return r.text();})"
    ".then(function(html){apply(html);return true;}).catch(function(){return false;});}"
    "function tick(){fetch('__STATE__',{credentials:'same-origin',cache:'no-store'})"
    ".then(function(r){return r.ok?r.json():null;}).then(function(s){"
    "if(!s){setTimeout(tick," + str(POLL_SLOW_MS) + ");return;}"
    "var same=s.seq===seq&&s.pending===pending;"
    "return (same?Promise.resolve(true):pull()).then(function(ok){"
    "if(ok){seq=s.seq;pending=s.pending;if(!s.pending){return;}}"
    "wait=Math.min(wait*1.5," + str(POLL_SLOW_MS) + ");setTimeout(tick,wait);});})"
    ".catch(function(){setTimeout(tick," + str(POLL_SLOW_MS) + ");});}"
    "try{var es=new EventSource('/api/v1/events?since=__EVSEQ__');"
    "['chat','update','resync'].forEach(function(t){es.addEventListener(t,pull);});}catch(e){}"
    "setTimeout(tick,wait);})();</script>")


def swap_poll_script(seq, state_path, page_path, region_ids, event_seq=None):
    """Update ``region_ids`` in place from ``page_path`` when ``state_path``
    reports a new seq or a finished turn.

    ``seq`` is the transcript's seq. The event stream has its own counter,
    so it starts from ``event_seq`` (the stream's seq when the page was
    built): only an event after this page was rendered updates it."""
    if event_seq is None:
        from .api_v1 import current_seq
        event_seq = current_seq()
    return (SWAP_SCRIPT.replace("__STATE__", state_path).replace("__PAGE__", page_path)
            .replace("__IDS__", json.dumps(list(region_ids)))
            .replace("__SEQ__", str(int(seq))).replace("__EVSEQ__", str(int(event_seq))))
