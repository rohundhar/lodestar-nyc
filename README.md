# RentSearch

Turns the apartment alerts you already get by email into a daily list where every NYC
listing arrives pre-researched.

You keep using StreetEasy, Zillow or whatever sites you like. RentSearch reads their
alert emails each morning and, for every new listing, looks up:

- **the building** — whether it's in a FEMA flood zone, whether it has registered
  rent-stabilized units, and its open housing-code violations;
- **the surroundings** — walking times to the nearest grocery, subway (and which lines),
  coffee, deli, park and public library;
- **your commute** — door-to-door subway/bus time to up to three places you name;
- **the price** — how the rent compares with the neighbourhood median for that bedroom count.

It never scrapes listing sites. It only reads your own inbox.

Everything runs on your laptop. Nothing is uploaded anywhere except the API calls it
makes to Google Maps and Claude.

---

## Status right now

This is a work in progress. Here's what you can actually do today.

| | Status |
|---|---|
| Read your alert emails and extract the listings | **Works** |
| Merge the same apartment advertised on several sites | **Works** |
| Housing-code violations, nearby places, commute times | **Works** |
| Flood zones, rent stabilization, rent-vs-neighbourhood | **Not yet** — needs the public datasets downloaded (Phase 2) |
| A web dashboard to browse and filter listings | **Not yet** — Phase 9 |
| Running itself automatically every morning at 7am | **Not yet** — Phase 8 |

So today you can run it by hand and get listings with commute times, nearby
places and violations filled in. The three building/price checks will be blank until the
public datasets are built. `./rentsearch doctor` (Step 6) will tell you exactly that.

---

## Before you start

You'll need:

- **a Mac** (this is built for macOS)
- **about 30 minutes** for first-time setup
- **a Gmail account** — the one your apartment alerts arrive at
- **two API keys**, from Google and Anthropic. Both charge per use. Expect roughly
  **5–10 cents per new listing** researched, so a busy day with 30 new listings costs
  a couple of dollars. Repeat listings in a building you've already seen are free for
  30–90 days, because the results are cached.

If a step below mentions a "terminal", that's the black-and-white Terminal app in your
Applications → Utilities folder. You can copy and paste each command.

---

## Step 1 — Install it

Open Terminal and paste these one at a time.

Install Homebrew, a tool that installs other tools. (Skip if you already have it.)

```bash
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
```

Install `uv`, which manages the right version of Python for this project:

```bash
brew install uv
```

Go to the project folder and install it:

```bash
cd ~/Desktop/Projects/RentSearch
make setup
```

That last command downloads Python 3.12 and everything the project needs. It takes a
minute or two.

Check it worked:

```bash
make check
```

You should see a few hundred tests pass and `Contracts: 2 kept, 0 broken`. If so, the
software is fine and anything that goes wrong later is a settings problem.

**Two kinds of command from here on.** `make ...` installs and tests the project;
`./rentsearch ...` is the app itself. Both must be run from this folder.

---

## Step 2 — Get your three credentials

### 2a. A Gmail "app password"

Google won't let a program sign in with your normal password, so you create a separate
16-character one just for RentSearch.

1. Go to <https://myaccount.google.com/security>.
2. Turn on **2-Step Verification** if it isn't already. Google requires this before it
   will offer app passwords at all.
3. Go to <https://myaccount.google.com/apppasswords>.
4. Type `RentSearch` as the name and click **Create**.
5. Copy the 16-character password it shows you. You won't be able to see it again.

This password only lets RentSearch *read* your mail. It never marks anything as read,
never deletes anything, and never sends anything.

### 2b. A Google Maps key

This powers addresses, walking times and transit directions.

1. Go to <https://console.cloud.google.com/>.
2. Create a project (any name).
3. Enable these **three** APIs — search each by name and click Enable:
   - **Geocoding API**
   - **Places API (New)** ← make sure it's the one that says "(New)"
   - **Routes API**
4. Go to **APIs & Services → Credentials → Create credentials → API key**.
5. Copy the key.

**Do this too:** still in the Cloud Console, set a daily spending cap under
**APIs & Services → each API → Quotas**. It's the difference between a surprise of a few
dollars and a surprise of a few hundred.

### 2c. An Anthropic (Claude) key

This reads your alert emails and writes the one-line verdict on each listing.

1. Go to <https://console.anthropic.com/>.
2. Add some credit (a few dollars goes a long way here).
3. Go to **API Keys → Create Key** and copy it.

---

## Step 3 — Save your credentials

In Terminal, from the project folder:

```bash
cp .env.example .env
open -e .env
```

That opens a text file. Fill in the values you just collected, so it looks like this —
no quotes, no spaces around the `=`:

```
GMAIL_ADDRESS=you@gmail.com
GMAIL_APP_PASSWORD=abcdefghijklmnop
ANTHROPIC_API_KEY=sk-ant-...
GOOGLE_MAPS_API_KEY=AIza...
NYC_OPENDATA_APP_TOKEN=
ADMIN_PASSCODE=pick-anything
RENTSEARCH_DB=data/rentsearch.db
```

Leave `NYC_OPENDATA_APP_TOKEN` blank — it's optional and only raises a rate limit.
`ADMIN_PASSCODE` can be anything; it protects the dashboard's admin page later.

Save and close the file.

**This file is private.** It's already excluded from version control, so it won't be
committed or shared. Don't paste its contents into a chat or an email.

---

## Step 4 — Point your alerts at RentSearch

RentSearch finds **StreetEasy, Zillow and Apartments.com** alerts in your inbox
automatically. You don't have to do anything for those three.

For **any other site** — a broker's mailing list, Craigslist, Renthop — you add a Gmail
label so RentSearch knows to read them:

1. In Gmail, click the gear → **See all settings** → **Labels** → **Create new label**.
2. Name it exactly `RentSearch` (capital R, capital S).
3. Go to **Filters and Blocked Addresses** → **Create a new filter**.
4. In **From**, put the sender's address, then click **Create filter**.
5. Tick **Apply the label** and choose `RentSearch`.

You can also just apply the label by hand to any email you want researched.

Now set up the alerts themselves on the listing sites, if you haven't: search for what
you want, then save the search and ask for email alerts. RentSearch reads whatever
arrives.

---

## Step 5 — Say where you commute to

Up to three places. Each one gets a door-to-door transit time on every listing.

```bash
./rentsearch destination add "Work" "350 Fifth Ave, New York, NY 10118"
./rentsearch destination add "Gym" "Chelsea Piers, New York, NY"
```

To see or change them:

```bash
./rentsearch destination list
./rentsearch destination remove 2
```

Use a full address with the street number. If RentSearch can't find the address it will
say so rather than save something wrong.

(This moves to a Settings page in the web dashboard once that's built.)

---

## Step 6 — Check everything is wired up

```bash
./rentsearch doctor
```

This checks each credential, opens the database, and reports what's missing.
You're looking for `ok` next to the four required credentials:

```
secrets
  ok  GMAIL_ADDRESS
  ok  GMAIL_APP_PASSWORD
  ok  ANTHROPIC_API_KEY
  ok  GOOGLE_MAPS_API_KEY
```

**You will also see six missing datasets**, like this:

```
static datasets
  --  flood_effective_2007.geojson missing
  --  rent_stabilized.csv missing
  ...
```

**That's expected right now** — building those is the next piece of work (Phase 2).
Until then, flood zones, rent stabilization and the rent comparison stay blank. Everything
else works. The command exits with an error code because of them, which is correct;
it isn't a problem with your setup.

---

## Step 7 — Run it

```bash
./rentsearch run
```

It reads any alerts that arrived since the last run (the first time, it looks back three
days), researches each new listing, and saves the results. Expect it to take a minute or
two, longer the first time.

You'll get a summary like:

```
run a1b2c3d4e5f6: partial
  alerts                 2
  parsed_listings        5
  geocoded               5
  listings               4
  scanned                4
```

`listings` is lower than `parsed_listings` when the same apartment was advertised on more
than one site — that's the de-duplication working.

`partial` means it finished but something was incomplete; the missing datasets from
Step 6 will cause that until Phase 2 lands. `ok` means everything succeeded, and
`failed` means it couldn't start at all — almost always a wrong Gmail app password.

Run it again whenever you like. It won't re-process mail it has already seen, and
re-running the same day adds nothing.

### Where your data lives

Everything is in one file: `data/rentsearch.db`. To look inside it today you need a
SQLite browser such as [DB Browser for SQLite](https://sqlitebrowser.org/) — the
friendly web dashboard is Phase 9.

Nothing leaves your laptop except the API calls to Google and Anthropic.

---

## Coming next

| | What it unlocks |
|---|---|
| **Phase 2** | Downloads the public datasets, so flood zones, rent stabilization and the rent comparison start working. |
| **Phase 8** | `make worker` plus a scheduled 7am run, so this happens every morning without you. |
| **Phase 9** | The dashboard: a sortable table, filters, a map and a page per listing. `make dashboard` will open it in your browser. |

`make dashboard` exists as a command but has nothing to serve yet.

---

## If something goes wrong

| What you see | What it means |
|---|---|
| `make: command not found` | You're not in the project folder. Run `cd ~/Desktop/Projects/RentSearch` first. |
| `No module named 'rentsearch'` | Run `make setup` again. Always use `make ...` or `./rentsearch ...`, never `uv run ...` directly — see the note below. |
| run ends `failed`, mentions `imap` | The Gmail app password is wrong, or 2-Step Verification is off. Redo Step 2a. |
| `GOOGLE_MAPS_API_KEY is not set` | `.env` is missing or misspelled. Check Step 3. |
| `REQUEST_DENIED` or `INVALID_ARGUMENT` from Google | One of the three APIs isn't enabled, or the key is restricted. Redo Step 2b, checking you enabled **Places API (New)**. |
| `0 alerts` every time | No alert mail has arrived since the last run, or other sites' mail isn't labelled `RentSearch`. Check Step 4. |
| Commute columns are empty | No destinations saved. See Step 5. They fill in on the *next* run after you add one. |
| Flood / stabilization / price comparison blank | Expected until Phase 2. See Step 6. |

**Why `make` and `./rentsearch`, not `uv run`:** `uv run` re-installs as it goes, and in
doing so macOS marks a file hidden that Python then ignores — which breaks
`import rentsearch`. Both wrappers work around it. If you've already hit this,
`make unhide` fixes it.

---

## For developers

- `CLAUDE.md` is the repository map; `core/CLAUDE.md` and `dashboard/CLAUDE.md` cover
  each package.
- `Documents/Design Doc.pdf` and `Documents/Technical Spec.pdf` are the authoritative design.
- `make check` runs the offline test suite and the layer-boundary contract. The suite
  needs no API keys and no network.
- `make test-live` runs the tests that do hit real services.
- Places where the implementation knowingly departs from the Technical Spec are marked
  `# SPEC:` in the source, with the reason.
