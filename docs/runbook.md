# Runbook

Everything you might need to do to Tideline in production, with the commands.
Account 053578820490, region ca-central-1. Two Lambda functions:
`tideline-run` (the checks, 1st and 15th at 07:00 Pacific) and `tideline-web`
(the dashboard, behind CloudFront).

Sign in first:

```bash
aws sso login --profile sitewatch
export AWS_PROFILE=sitewatch AWS_REGION=ca-central-1
```

## Sign in to the dashboard
https://status.obwebdesign.ca/ (username `owen`). The password is in Parameter
Store; this prints it in your own terminal only:

```bash
aws ssm get-parameter --name /sitewatch/dashboard_password --with-decryption \
  --query Parameter.Value --output text
```

## See what happened
Every check result is one JSON line in the run's log:

```bash
aws logs tail /aws/lambda/tideline-run --since 2d
aws logs tail /aws/lambda/tideline-run --since 2d --filter-pattern '"run_finished"'
aws logs tail /aws/lambda/tideline-web --since 1h      # the dashboard
```

## Run the checks now
Rather than waiting for the 1st or 15th (it takes about 20 seconds):

```bash
aws lambda invoke --function-name tideline-run --cli-binary-format raw-in-base64-out \
  --payload '{"task":"run"}' /dev/stdout
# only one kind, or one site, e.g. after fixing something:
aws lambda invoke --function-name tideline-run --cli-binary-format raw-in-base64-out \
  --payload '{"task":"run","kind":"email_auth","site":"davesbakery.ca"}' /dev/stdout
```

A run emails Owen only if something changed since the last one.

## Deploy
From the laptop, with a clean git tree:

```bash
scripts/deploy.sh
```

Sign in first if the SSO session has lapsed (it lasts 8 hours):
`aws sso login --profile sitewatch`, then Allow in the browser.

It builds the arm64 image, pushes it to ECR tagged with the commit, points the
three functions at it (run, web, demo), applies any new migration to the real
database, rebuilds the demo's database with the new code (about a minute: the
migrate never touches `showcase.db`, so without this a change to the database's
shape breaks every demo page until the 6:00 rebuild, as it did on Dec 4 2026),
then checks both `/healthz` addresses and the demo's front page. `/healthz`
never reads a database; the demo page does, so a deploy that breaks the pages
fails here.

The GitHub Actions workflow (`.github/workflows/deploy.yml`) has the same steps
and starts on every push to `main`, but AWS refuses its sign-in: on Dec 4 2026
the "Assume the deploy role (OIDC)" step retried for two minutes and was
cancelled, as on Oct 1. The role, the OIDC provider and the trust
(`repo:Owenbrown18/tideline:ref:refs/heads/main`) all exist, so the cause is
still to find (the step only prints AWS's reason when it gives up). Until then,
cancel that run after a push (`gh run cancel <id>`) so it can't overlap the
laptop deploy, and deploy from the laptop. CI (the tests and the image build)
runs on GitHub and passes.

## Roll back
Point both functions at an earlier image (ECR keeps the last 3):

```bash
aws ecr describe-images --repository-name sitewatch \
  --query 'reverse(sort_by(imageDetails,&imagePushedAt))[].[imageTags[0],imagePushedAt]' --output text
for fn in tideline-run tideline-web; do
  aws lambda update-function-code --function-name $fn \
    --image-uri 053578820490.dkr.ecr.ca-central-1.amazonaws.com/sitewatch:<tag>
done
```

A migration is not undone by this; so far every migration only adds things, so
older code keeps working against a newer database.

Rolling back past b42e805 (Dec 4 2026)? Take `care_plan` and `site_editor` out
of the site list and push it first: older code refuses both fields ("Change the
site list"). The demo can stay on the newer image.

## Change the site list
**Every live site OBdesign hosts is on the list, care plan or not** (Hosting &
Handover Plan, decision 6, Dec 3 2026). Add a site the day it goes live on its
own domain; set `active: false` (never delete it) when its owner leaves
OBdesign's hosting, which keeps its history and closes its incidents.

Two fields say how a problem on the client's side is handled (README, "Whose
side"; both optional):

```yaml
  - name: Saltspring Pottery Studio
    domain: saltspringpottery.ca
    expected_text: "Saltspring Pottery"
    care_plan: true      # on the care plan: Owen fixes their side too, no heads-up
    site_editor: false   # no editor of their own: a links heads-up won't mention one
```

`care_plan` defaults to false and `site_editor` to true. Change `care_plan` the
day a client joins or leaves the plan.

The code that reads them went live on Dec 4 2026 (b42e805), and the list
pushed that night (version 9) marks the four sites with no editor of their own:
Adrienne Hughes, Maid In Victoria, Suzanne Gay Music and Nicol Construction.
Nobody was on the care plan yet. A run copies both fields into the database
(the API's `care_plan`), so a change shows there from the next run. An image
from before Dec 4 refuses any field it doesn't know, so after a roll back past
b42e805, take both fields out of the list before the next run, or the whole run
fails (the "run failed" alarm).

`sites.yaml` is not in git. Production reads it from Parameter Store at the
start of every run:

```bash
aws ssm put-parameter --name /sitewatch/sites_yaml --type SecureString --overwrite \
  --value "$(grep -v '^[[:space:]]*#' sites.yaml)"
```

The comment lines stay in the file and are left out of the push: a standard
parameter holds at most 4,096 characters, and on Dec 3 2026 the file reached
4,101 with them (2,388 without; 2,847 at 22 sites the same evening; 2,939 with the
`site_editor` lines on Dec 4). Kathleen Collins and Pinto Goods & Refillery
sat in the file but not in production for days because of it, until Alli Brodie
Art's launch pushed all three. Check what's live with
`aws ssm get-parameter --name /sitewatch/sites_yaml --with-decryption --query Parameter.Value --output text`.
Past about 4,000 characters without comments (roughly 30 sites), the parameter
needs the advanced tier (`--tier Advanced`, $0.05 a month): Owen's call.

It takes effect at the next run; run now (above) to apply it straight away.

## Rotate a secret

```bash
aws ssm put-parameter --name /sitewatch/dashboard_password --type SecureString \
  --overwrite --value "$(openssl rand -base64 30)"
# make both functions start fresh, so they read it now rather than within the hour:
for fn in tideline-run tideline-web; do
  aws lambda update-function-configuration --function-name $fn \
    --description "secrets rotated $(date +%F)" >/dev/null
done
```

Changing the dashboard password also signs every browser out (the session
cookie is signed with a key derived from it).

## Backups and restore
The database is one file, `s3://sitewatch-data-053578820490/tideline.db`, and
the bucket keeps every earlier version for 90 days: each run's upload is a
backup of the state before it. List them:

```bash
aws s3api list-object-versions --bucket sitewatch-data-053578820490 --prefix tideline.db \
  --query 'Versions[].[VersionId,LastModified,Size]' --output text
```

Check a version (download it and count the rows, touching nothing live):

```bash
aws s3api get-object --bucket sitewatch-data-053578820490 --key tideline.db \
  --version-id <id> /tmp/check.db >/dev/null
sqlite3 /tmp/check.db "select count(*) from sites; select count(*) from check_results;"
```

Restore it (copying an old version over the current one makes it the newest):

```bash
aws s3api copy-object --bucket sitewatch-data-053578820490 --key tideline.db \
  --copy-source "sitewatch-data-053578820490/tideline.db?versionId=<id>"
```

The dashboard picks it up on its next request; the next run starts from it.

The final Postgres backup from version 1 is kept, not expiring, at
`archive/final-postgres-2026-09-18T05-25-51Z.sql.gz`.
`scripts/postgres_to_sqlite.py` turns such a dump (restored into a local
Postgres) into a SQLite file.

| Date | What was restored | Result |
|---|---|---|
| 2026-09-17 | Postgres dump `sitewatch-2026-09-17T22-58-10Z.sql.gz` into a scratch database | 11 sites, 66 checks, 169 results, 11 DNS baselines. Under a minute. |
| 2026-09-18 | Final Postgres dump, restored locally, then copied to SQLite | Every table's row count matched: 11 sites, 88 checks, 2,687 results, 28 incidents, 33 alerts, 22 rollups, 11 baselines. |

## Accept a DNS change
DNS drift opens an incident that stays open until the new records are accepted.
On the dashboard: open the site, and press "Accept the new DNS records". Or:

```bash
TOKEN=$(aws ssm get-parameter --name /sitewatch/api_token --with-decryption --query Parameter.Value --output text)
curl -s -X POST -H "Authorization: Bearer $TOKEN" \
  https://status.obwebdesign.ca/sites/<id>/dns-baseline/accept
```

The old baseline is kept as history. Addresses behind a CNAME are deliberately
not compared: Vercel rotates the addresses behind `www`, which produced seven
false drift incidents on 2026-09-17 before the rule was added.

## Emails and alarms
Two separate paths, on purpose:

- **Run summaries and monthly reports** go out as SES email from
  `tideline@obwebdesign.ca` to Owen. The run sends these. A summary goes only
  when something changed; reports go with the run on the 1st.
- **The "run failed" alarm** (`tideline-run-failed`) goes through CloudWatch to
  SNS to Owen's email. It does not depend on Tideline's code working.

Resend a month's reports:

```bash
aws lambda invoke --function-name tideline-run --cli-binary-format raw-in-base64-out \
  --payload '{"task":"report","month":"2026-09"}' /dev/stdout
```

Reports are also pages: `https://status.obwebdesign.ca/reports/<site_id>/2026-09`.

## A heads-up to send
When a problem is on the client's side and they are not on the care plan, the
run summary says "1 heads-up to send" in its subject and carries the email
under the problem. The same words are on the site's page in the dashboard,
with a Copy button (if the browser refuses the clipboard, the button selects
the words for Cmd+C instead). Tideline never sends it.

1. **Check the facts first.** For a domain, look it up yourself (the
   registrar's site, or `whois`): a renewal on auto-renew with a good card
   needs no email. When the registrar on record is a wholesaler (Open
   Provider, Tucows, CentralNic), the summary says so and the heads-up says
   "wherever you registered it"; if you know where they sign in (often
   Hostinger for a .ca), put that in.
2. **Send it from `owenbrown@obwebdesign.ca`**, to the address in the client's
   vault note (`email`, or `news_email`), opening with their name (`news_hi`).
   Change "Hi," to "Hi Dan,". Nothing else needs changing.
3. **A client you text instead** (`news_off`, like Nicol Construction): say the
   same thing in a text, or just renew it if the card is yours.
4. If they ask you to do it: it's $40 an hour, logged as a change request in
   their note.

A heads-up comes with the run that finds the problem, and again only if it
gets worse (a renewal 20 days out is a warning; under 7 days it turns critical,
and that heads-up says to renew today). In between, the problem sits on each
summary's "still open" list, and the dashboard's copy always quotes the latest
check (the days left, the links still broken).

## The dashboard's address
`status.obwebdesign.ca` is a CNAME at Hostinger to CloudFront. CloudFront's own
address and the records it needs are Terraform outputs:

```bash
cd infra && terraform output dns_record_for_the_dashboard certificate_validation_record certificate_status
```

The certificate (ACM, in us-east-1) is validated by a CNAME at Hostinger and
renews itself as long as that record stays.

## The public demo
https://tideline.obwebdesign.ca is `tideline-demo`: the dashboard in demo mode
(no sign-in, read-only) over `s3://sitewatch-data-053578820490/showcase.db`.
The scheduler rebuilds that file at 06:00 Pacific every day; rebuild it now:

```bash
aws lambda invoke --function-name tideline-demo --cli-binary-format raw-in-base64-out \
  --payload '{"task":"showcase"}' /dev/stdout
```

It has its own role (the showcase file only) and cannot see real data. To take
product photos from the same data: `scripts/photos.sh` (Chrome and ffmpeg).

## If the dashboard is down
1. `curl -si https://status.obwebdesign.ca/healthz` (expect 200).
2. `aws logs tail /aws/lambda/tideline-web --since 30m` for the error.
3. The function URL directly (skips CloudFront): `terraform output function_url`,
   then `curl -si <url>healthz`. If that works, the problem is CloudFront or DNS.
4. `aws lambda get-function --function-name tideline-web --query 'Configuration.[State,LastUpdateStatus]'`.

## Costs
Expected under USD 1 a month (README section 8). A budget (`tideline-monthly`)
emails Owen when the month's actual or forecast bill passes USD 3. Check the
month so far:

```bash
aws ce get-cost-and-usage --time-period Start=$(date +%Y-%m-01),End=$(date +%F) \
  --granularity MONTHLY --metrics UnblendedCost --group-by Type=DIMENSION,Key=SERVICE
```

Tear everything down (functions, schedule, CloudFront, alarm). Terraform will
refuse to delete the S3 bucket while it still holds the database, which is the
point: empty it by hand only if the history really is not wanted.

```bash
cd infra && terraform destroy -var image_tag=unused
```
