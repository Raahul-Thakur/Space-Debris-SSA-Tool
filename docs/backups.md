# Database backups

A GitHub Actions workflow (`.github/workflows/backup.yml`) copies the
Supabase database every night at 03:17 UTC. Each copy is a `pg_dump` in
custom format, checked to be readable, and encrypted with
[age](https://age-encryption.org) to your public key. The private key that
can read it stays with you. The encrypted file is then kept in one of two
places:

| Where | When | Kept for | Needs |
|---|---|---|---|
| **GitHub Actions artifact** | R2 is not set up (the default) | 90 days | nothing beyond the two settings below |
| **Cloudflare R2 bucket** | all four R2 settings are present | as long as the bucket's lifecycle rule says | a Cloudflare account with R2 enabled (asks for a card) |

It matters because the free Supabase plan has no point-in-time recovery, and
the database holds every account, the waitlist, the billing ledger and every
Pro grant.

!!! note "Artifacts in a public repository"
    Anyone signed in to GitHub can download this repository's artifacts. The
    backup is only ever uploaded encrypted, so what they get is ciphertext;
    without your private key it cannot be read. Keep the key out of the
    repository and off any machine that might push it.

Until the database URL and the public key are set, the workflow runs, notes
that it is not set up, and does nothing.

## Set it up (about 10 minutes)

1. **Make a key pair** on your own computer, *outside* the project folder
   (install `age` from [its releases page](https://github.com/FiloSottile/age/releases),
   or `winget install FiloSottile.age` on Windows):

    ```bash
    age-keygen -o sdebris-backup.key
    ```

    It prints a line beginning `Public key: age1...`. Put the contents of
    `sdebris-backup.key` in your password manager, keep one offline copy,
    then delete the file. Without it the backups cannot be read, and nobody
    can recover it for you. (`*.key` is in `.gitignore` as a safety net.)

2. **Find the database URL.** Supabase → *Connect* → *Session pooler*
   (port **5432**). Use it exactly as shown, starting `postgresql://`, with
   your database password filled in.

3. **Add them to GitHub** → *Settings → Secrets and variables → Actions*:

    | Kind | Name | Value |
    |------|------|-------|
    | Secret | `SDEBRIS_BACKUP_DATABASE_URL` | the session pooler URL |
    | Variable | `BACKUP_AGE_RECIPIENT` | the `age1...` public key |

4. **Run it once by hand:** *Actions → Database backup → Run workflow*. The
   run's summary page lists an artifact named `sdebris-backup-<time>`.

### Optional: Cloudflare R2 instead

For copies kept longer than 90 days, create an R2 bucket (e.g.
`sdebris-backups`, with a lifecycle rule deleting `daily/` after 30 days) and
an API token with *Object Read & Write* on that bucket only, then add:

| Kind | Name | Value |
|------|------|-------|
| Secret | `BACKUP_R2_ACCESS_KEY_ID` | R2 access key id |
| Secret | `BACKUP_R2_SECRET_ACCESS_KEY` | R2 secret |
| Variable | `BACKUP_R2_ENDPOINT` | `https://<account-id>.r2.cloudflarestorage.com` |
| Variable | `BACKUP_R2_BUCKET` | the bucket name |

With all four present, backups go to R2 and no artifact is made. The log
ends with `uploaded daily/sdebris-<time>.pgc.age`.

## Restore

Practise this once before you need it, against a scratch database.

```bash
# 1. Download a backup: from the workflow run's Artifacts section (a .zip
#    holding the .pgc.age file -- unzip it), or from the R2 bucket
# 2. Decrypt it with your private key
age --decrypt -i sdebris-backup.key -o restore.pgc sdebris-20261107T031700Z.pgc.age

# 3. Restore into an empty database (a new Supabase project, or local Postgres)
pg_restore --no-owner --no-privileges --dbname "postgresql://...target..." restore.pgc
```

After restoring into a new Supabase project, run the migrations
(`python -m alembic upgrade head`) so the row-level security and grant
settings are reapplied, then point `SDEBRIS_DATABASE_URL` on Render at it.
