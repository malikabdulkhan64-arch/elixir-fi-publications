# ELIXIR Finland publications (Zenodo copy)

An automatic copy of **all** records in the ELIXIR Finland Zenodo community
(https://zenodo.org/communities/elixir-fi): extracted PDF text and
`records/manifest.json` (title, date, authors, description, keywords,
Zenodo link, DOI).

The GitHub Action `.github/workflows/sync-zenodo.yml` runs every Monday,
or when you press **Actions → Sync Zenodo community → Run workflow**.
It only downloads records that are new or changed, so weekly runs take
a minute or two. The first full run can take longer; if it stops early,
the progress is saved and the next run continues where it left off.

Used by the `elixir-publication-storyteller` Claude plugin (handbooks,
videos, questions) when zenodo.org cannot be reached directly. The
publications keep their original Zenodo licences; see each record's page.
