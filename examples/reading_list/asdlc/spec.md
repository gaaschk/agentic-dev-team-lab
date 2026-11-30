# Reading-list living spec (baseline)

- RL-1: Menu choice 1 prompts for title and author and confirms saving with
  `Book added.`.
- RL-2: Menu choice 2 lists saved books with a number, title, and author,
  for example `1. Dune — Frank Herbert`. Choice 3 exits.
- RL-3: A new process can list books saved by a previous process.
  Data lives in a local JSON file. `READINGLIST_FILE` overrides its path.
- The app is a standard-library Python CLI with `readinglist.py` and
  `store.py`. It runs offline, accepts scripted stdin, and needs no service.

Search is not part of the baseline. The scoped change is in PBI-001.
