<!-- man: pod-mail-peers 7 peer sync: hubs and Dovecot servers kept identical -->
# Peer sync

(`store/mailhub_peersync.py`, the `peersync` mode of the store
image): keeps every local user identical with the same mailbox on one or
more peers: other hubs, or an existing Dovecot 2.3/2.4 server that is being
retired. It is two-way (mail, flags, folders, moves, deletes) and uses
Dovecot's dsync over the doveadm protocol (TCP 12345). Dovecot 2.4 no longer
has its replicator service, so the sidecar decides when to sync: when a
user's Maildir changes here (checked every `watch_seconds`), and for every
user every `interval_seconds` (how changes made on a peer arrive). The first
sync of a user with a peer is a full one so that mailboxes existing on both
sides are merged; a marker `.peersync-<peer>` in the user's home records it.
A peer that is down is retried with backoff and does not hold up the others.
See `store/peers.example.toml`.

    # a store that accepts syncs: mount its doveadm password as a secret
    podman run -d --name store ... --secret hub-doveadm,target=mailhub-doveadm,mode=0400 \
        localhost/mailhub-store
    # the sidecar: same image and mail volume, as vmail
    podman run -d --name peersync --user 5000 -v <mail volume>:/srv/mail \
        -v <site dir>:/etc/mailhub:ro --secret oldserver-doveadm,uid=5000,mode=0400 \
        localhost/mailhub-store peersync

Peer logins may differ from hub users (`users = { kc = "kevin" }`): the hub
runs the sync as the peer's login against the local user's Maildir without
looking that name up, so the mapping creates no login on the hub.

An existing Dovecot server joins as a peer with its doveadm listener and a
password (2.3 syntax):

    doveadm_password = <long random secret>
    service doveadm {
      inet_listener {
        port = 12345
      }
    }

A peer with `direction = "pull"` is copied one way: the hub becomes an exact
copy of it (`doveadm backup -R`) and nothing is written to it. Use it to run
beside a server that must not be changed. Writes on the hub to the users it
maps are undone; the hub's Maildir is kept aside, never deleted.

The doveadm password gives full access to every mailbox on that server, and
the protocol is plain text unless `tls = "tls"` is used. Keep port 12345 to
the LAN (block it at the edge, IPv6 included); between sites use TLS or a
tunnel.

A peer copies mail as it changes, deletions included: it is a mirror, not a
backup. For copies to go back to, see [backup.md](backup.md).
