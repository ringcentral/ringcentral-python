import urllib.parse
import base64
import re


def is_third():
    """Return True because all supported Python versions are Python 3."""
    return True


def urlencode(s):
    """
        Encodes the given dictionary `s` into a URL-encoded string.

        Parameters:
            s (dict): A dictionary containing the key-value pairs to be encoded.

        Returns:
            str: A URL-encoded string representing the input dictionary.
    """
    return urllib.parse.urlencode(s)


def iterator(thing):
    """
    Returns an iterator over key-value pairs of `thing`.

    If `thing` has an `iteritems` method, it is used; otherwise, `thing.items()` is iterated over.

    Parameters:
        thing: An iterable object.

    Returns:
        iterator: An iterator over the key-value pairs of `thing`.
    """
    return thing.iteritems() if hasattr(thing, 'iteritems') else iter(thing.items())


def base64encode(s):
    """
    Encodes the input string `s` into base64 format.

    Parameters:
        s (str): The string to be encoded.

    Returns:
        str: The base64 encoded string.

    """
    return str(base64.b64encode(bytes(s, 'utf8')), 'utf8')


def tostr(s):
    """Decode a UTF-8 byte sequence to a string."""
    return str(s, 'utf8')


def clean_decrypted(s):
    """
    Removes control characters U+0001 through U+0010 and trims whitespace.

    Parameters:
        s (str): The decrypted string to be cleaned.

    Returns:
        str: The cleaned decrypted string.
    """
    return re.sub(r"[\u0001-\u0010]", '', s).strip()