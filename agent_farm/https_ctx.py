"""One shared TLS setup for every outbound HTTPS call.

Why this exists: the Windows build runs on a bundled (embeddable)
Python. That Python ships no CA certificate bundle and does not read
the Windows certificate store, so urllib's default verification
fails for every venue with CERTIFICATE_VERIFY_FAILED ("unable to
get local issuer certificate") -- the first real-Windows run opened
fine and then showed every market feed broken with exactly that
error. Linux never hit it because the system store is there.

The fix is one shared context: the platform default context with
the certifi bundle loaded into it when certifi is importable (it is
bundled in the Windows package and present in normal installs).
Loading certifi in addition to -- never instead of -- the platform
store keeps Linux behaving exactly as before while giving the
bundled Windows Python the CA chain it ships without. Every HTTPS
call site routes through here so no lane can quietly go back to a
bare urlopen and fail on its own.
"""
import ssl
import urllib.request

_CONTEXT = None


def ca_bundle_path():
    """The certifi CA bundle path, or None when certifi is absent."""
    try:
        import certifi
        return certifi.where()
    except Exception:
        return None


def https_context():
    """The one shared verifying context for outbound HTTPS."""
    global _CONTEXT
    if _CONTEXT is None:
        ctx = ssl.create_default_context()
        bundle = ca_bundle_path()
        if bundle:
            try:
                ctx.load_verify_locations(cafile=bundle)
            except Exception:
                ctx = ssl.create_default_context(cafile=bundle)
        _CONTEXT = ctx
    return _CONTEXT


def urlopen(request, timeout=None, **kwargs):
    """urllib.request.urlopen with the shared context for HTTPS.

    Plain HTTP (the local model on 127.0.0.1) is passed through
    untouched -- urllib refuses a context on a non-HTTPS request,
    and localhost needs no certificate anyway.
    """
    url = (request.full_url if hasattr(request, "full_url")
           else str(request))
    if url.lower().startswith("https:"):
        kwargs.setdefault("context", https_context())
    if timeout is not None:
        kwargs["timeout"] = timeout
    return urllib.request.urlopen(request, **kwargs)
