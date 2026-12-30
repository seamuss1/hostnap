Throwaway certificates for the tests. The private keys here protect nothing.

- `ca.pem`: a CA without the keyUsage extension, like the ones older Proxmox VE clusters have.
- `server.pem`: key and certificate for 127.0.0.1 and titan.example, signed by that CA.
- `renamed.pem`: the same CA, but for another name.
