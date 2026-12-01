<div align="center">

# 🔀 multiwan-fetch

**Download one file over every internet connection you have — at the same time.**

Wi-Fi + a USB-tethered phone + Ethernet → one download, combined speed.

<sub>Python (standard library only) · curl · Linux</sub>

</div>

---

## Why

Campus Wi-Fi is slow at peak hours, and a phone hotspot alone isn't much better. But plug the phone in over USB and the laptop has *two* connections, and a normal download still uses only one of them.

multiwan-fetch splits the file into byte ranges and pulls them in parallel, with each worker pinned to a different network interface. The speeds add up.

## How it works

1. Checks the URL for a size and `Accept-Ranges` support, following redirects.
2. Finds every interface that is up, has an IPv4 address, and has a default route.
3. Splits the file into chunks and starts N workers per interface. Each one runs `curl --interface <iface>` for its byte range.
4. Writes each chunk at its offset in a `.turbo_part` file and checks the chunk's length before accepting it.
5. Saves progress to a small state file, so an interrupted download resumes where it stopped.
6. Shows live per-interface speed, total speed, and an ETA.

If the server doesn't support ranges, it falls back to a single normal download.

## Requirements

- Linux with `iproute2` (`ip`) and `curl`
- Python 3.8+ (no pip packages)
- Two or more connections to see a speed-up. With one connection it still works, as a parallel-range downloader.

## Usage

```bash
git clone https://github.com/meet-the-1337/multiwan-fetch.git
cd multiwan-fetch

# Optional, once per boot: route each interface through its own gateway (needs root)
sudo ./setup_routing.sh

./multiwan_fetch.py https://example.com/big-file.iso -o big-file.iso
```

| Option | Meaning | Default |
| :--- | :--- | :--- |
| `-o, --output` | Where to save the file | `~/Downloads/<name from URL>` |
| `-w, --workers` | Parallel workers per interface | `4` |
| `-c, --cookies` | Cookie header for logged-in downloads | none |
| `-u, --user-agent` | Custom User-Agent | `multiwan-fetch/1.0` |

Stopped halfway? Run the same command again and it resumes.

### Why `setup_routing.sh`?

Binding a socket to an interface isn't always enough. Linux may still send the reply path through the main default route. The script adds one policy-routing table per interface, so traffic from each interface's IP leaves through that interface's own gateway. It also turns on TCP BBR and larger socket buffers. Nothing is permanent: a reboot undoes it.

## Safety

- TLS certificates are always verified. A download with an invalid certificate is refused.
- HTTP errors fail the chunk instead of writing an error page into your file.
- A chunk that keeps failing is retried 8 times and then given up on, so a dead link or a broken interface can't hang the download. Re-run the command to resume.

## Limits

- Linux only: interface binding and policy routing are Linux features.
- Only helps when the server supports range requests (most file hosts and CDNs do).
- Your total speed is still capped by each server's per-connection limits.

## Related

Want a GUI? [Plexo](https://github.com/anmolkapil/plexo) is a cross-platform desktop download manager that uses the same multi-connection idea.

## License

MIT — see [LICENSE](LICENSE).
