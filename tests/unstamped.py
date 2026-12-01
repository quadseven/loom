"""Test fakes that store what the bus wrote read it back without the
provenance block (bus/provenance.py), as a reader of GitHub does: `bare`
takes the block off every body in a parsed request."""
from bus import provenance


def bare(data):
    if isinstance(data, dict):
        return {k: (provenance.strip(v) if k == "body" and isinstance(v, str) and provenance.has(v)
                    else bare(v)) for k, v in data.items()}
    if isinstance(data, list):
        return [bare(v) for v in data]
    return data
