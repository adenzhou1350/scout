"""Contract checks for the intentionally faulty local teaching fixture."""

from array import array
import unittest

from buffer_writer import BufferWriter


class BufferWriterTests(unittest.TestCase):
    def collect(self, data):
        output = bytearray()

        def sink(chunk):
            self.assertIsInstance(chunk, bytes)
            count = min(2, len(chunk))
            output.extend(chunk[:count])
            return count

        count = BufferWriter(sink).write(data)
        return count, bytes(output)

    def test_bytes_partial_writes(self):
        self.assertEqual(self.collect(b"abcdef"), (6, b"abcdef"))

    def test_bytearray(self):
        self.assertEqual(self.collect(bytearray(b"abc")), (3, b"abc"))

    def test_multibyte_exporter_returns_bytes(self):
        data = array("I", [1, 257, 65539])
        expected = data.tobytes()
        self.assertEqual(self.collect(data), (len(expected), expected))

    def test_empty_does_not_call_sink(self):
        def sink(_):
            self.fail("empty write must not call the sink")

        self.assertEqual(BufferWriter(sink).write(b""), 0)

    def test_invalid_input(self):
        with self.assertRaises(TypeError):
            self.collect("abc")
        with memoryview(bytearray(b"abcd"))[::2] as view:
            with self.assertRaises(TypeError):
                self.collect(view)

    def test_zero_progress(self):
        with self.assertRaises(OSError):
            BufferWriter(lambda _: 0).write(b"x")


if __name__ == "__main__":
    unittest.main()
