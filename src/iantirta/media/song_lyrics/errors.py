

class LyricError(Exception):
    """ Raised when lyric exceptions. """


class LyricNotFound(LyricError):
    """ Raised when lyric is not found. """


class LyricIsInstrumental(LyricError):
    """ Raised when song is instrumental only.
    """
