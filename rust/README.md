# async-unzip-rs

Native extraction step for [async-unzip](https://github.com/dnikolayev/async-unzip).
It is not meant to be used on its own:

```bash
pip install "async-unzip[rust]"
```

Once it is installed, `unzip` and `unzip_stream` use it without any change to
the calling code, including calls that pass `backend`. A call that names
another `engine` keeps the one it asked for.

async-unzip still reads the central directory, checks every entry name and
chooses the destination. This extension does the rest for one entry with the
GIL released: read, inflate (zlib-rs), CRC-32, write.
