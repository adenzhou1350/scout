"""Deliberately faulty teaching fixture; not extracted from an upstream project."""


class BufferWriter:
    """Write a C-contiguous buffer to a byte sink, returning the byte count.

    The sink receives bytes and reports how many it consumed, possibly fewer
    than supplied. Keep writing until complete. A zero/invalid count is an error.
    Reject non-contiguous buffers and text with TypeError; never take ownership
    of a caller's memoryview. Propagate sink errors and release temporary exports
    even when the caller retains an exception traceback.
    """

    def __init__(self, sink):
        self.sink = sink

    def write(self, data):
        if not isinstance(data, bytes):
            raise TypeError("bytes required")
        offset = 0
        while offset < len(data):
            count = self.sink(data[offset:])
            if not isinstance(count, int) or isinstance(count, bool) or not 0 < count <= len(data) - offset:
                raise OSError("sink made invalid progress")
            offset += count
        return offset
