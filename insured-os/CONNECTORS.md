# Connectors

A connector lets Claude work with another tool, like your email or calendar. This page lists every tool Insured OS can work with: what it does, what access it needs, how you connect it, and whether it's ready in this version.

You connect official connectors yourself, in Claude's settings. Setup walks you through each one, step by step, and only offers the ones you actually use. Nothing here is required except the Claude Docs connector for the built-in CRM.

## How Claude picks a route

For each tool, Insured OS tries in this order:

1. An official connector.
2. A vetted community connector.
3. Zapier.
4. The browser or computer use, with you watching anything that changes data.

The route it picked is saved in your `settings.json`, so it only asks once.

## How to connect an official connector

1. In Claude, open Connectors: click Customize, then Connectors, or use the + menu in the message box. (Menu names shift now and then; if you don't see these, ask Claude "where do I add a connector?")
2. Find the tool and click Connect.
3. A sign-in window opens. Sign in to that tool's account.
4. Read the access screen. It lists what Claude will be able to do. Click Allow.
5. Back in Claude, the tool shows as connected.

If you use Claude in a work or team plan, your admin may need to turn a connector on first. Setup tells you if that's the case.

## Status key

- **Pilot**: works in this version.
- **Optional**: works in this version if you want it.
- **Coming in a 1.x update**: planned for a monthly update after the pilot.
- **Version 2**: comes in a later version.
- **Browser**: no connector; Claude uses the browser with you watching.

---

## Your CRM (where your contacts and pipeline live)

### Built-in CRM in Claude Sheets
- **What it does**: Gives you a CRM if you don't have one: leads, households, people, policies, pending cases, touches and a dashboard, all in one workbook. It's built for this version, and we're confirming it with the first pilot agents.
- **Access needed**: The Claude Docs connector, so Claude can create and fill the workbook.
- **How to connect**: Setup connects Claude Docs with you (Connectors, Claude Docs, Connect), then builds the workbook. If you'd rather use Google Sheets, it can use the Google Sheets connector instead. If neither is possible, it keeps a simple CRM as files in your data folder, which always works.
- **Status**: Pilot.

### GoHighLevel
- **What it does**: Contacts, conversations, texting, pipeline, calendars, workflows and the social planner.
- **Access needed**: A Private Integration key from your GoHighLevel sub-account. It can see the whole sub-account, so keep it private and only switch on what's needed.
- **How to connect**: Setup will walk you through making the key in GoHighLevel and adding it.
- **Status**: Coming in a 1.x update.

### HubSpot
- **What it does**: Contacts, deals, notes and tasks.
- **Access needed**: Sign in to HubSpot and allow access to contacts and deals.
- **How to connect**: Connectors, HubSpot, Connect.
- **Status**: Coming in a 1.x update.

### AgencyBloc, Ringy, Radiusbob, Insureio
- **What it does**: Your existing agency CRM or dialer.
- **Access needed**: A Zapier account, or you sign in while Claude uses the browser.
- **How to connect**: Through Zapier, or the browser. We check for new official connectors every release.
- **Status**: Coming in a 1.x update.

## Email, calendar and files

### Gmail
- **What it does**: Finds lead emails and carrier updates, and drafts replies for you to approve. Learns how you write from your sent email, only with your okay. Nothing about your clients is saved.
- **Access needed**: Read your email and create drafts.
- **How to connect**: Connectors, Gmail, Connect, then sign in with Google and click Allow.
- **Status**: Optional.

### Google Calendar
- **What it does**: Shows today's appointments, books meetings and sets reminders.
- **Access needed**: See and edit your calendar events.
- **How to connect**: Connectors, Google Calendar, Connect.
- **Status**: Optional.

### Google Drive, Docs and Sheets
- **What it does**: Finds files you keep in Drive, and can hold your CRM in Google Sheets if you prefer it.
- **Access needed**: See and edit the files you pick.
- **How to connect**: Connectors, then Google Drive (and Google Sheets or Docs if you want them).
- **Status**: Optional.

### Google Drive for desktop (an app, not a connector)
- **What it does**: Backs up your Insured OS data folder to Google Drive automatically.
- **Access needed**: Sign in to your Google account in the app.
- **How to connect**: Setup installs it where it can, then you sign in. Setup walks you through the steps.
- **Status**: Pilot. Not available on Linux; setup offers another backup there.

### Microsoft 365 (Outlook, Calendar, OneDrive)
- **What it does**: The same jobs as the Google tools, for agents who use Outlook. Learns how you write from your sent email, only with your okay. Nothing about your clients is saved.
- **Access needed**: Sign in with your Microsoft account and allow access.
- **How to connect**: Connectors, Microsoft 365.
- **Status**: Optional.

## Texting, calls and WhatsApp

### SMS
- **What it does**: By default, Claude drafts texts and you send them from your own phone, only to people who agreed to texts. An approved reminder template (birthday, review due, payment date) can go through a registered texting provider without asking you each time, only to people with texting consent on record, and it's checked again as it goes. Insured OS doesn't send on a timer of its own yet: you send it on the day.
- **Access needed**: Your CRM's texting, with your number registered for business texting (A2P 10DLC).
- **How to connect**: Comes with your CRM connection.
- **Status**: For the pilot, Claude drafts texts and you send them from your phone. CRM texting comes in a 1.x update.

### WhatsApp Business
- **What it does**: Messages clients who asked for WhatsApp.
- **Access needed**: WhatsApp Business through your CRM or one WhatsApp provider.
- **How to connect**: Needs setup with your CRM or provider.
- **Status**: Coming in a 1.x update.

## Meetings

### Fathom and other note takers
- **What it does**: Turns meeting recordings into notes, tasks and a follow-up draft.
- **Access needed**: Read your meeting transcripts.
- **How to connect**: A connector where one exists. Otherwise paste the transcript, or record a voice note.
- **Status**: Optional (pasting always works).

## Social media and content

### Metricool
- **What it does**: Schedules your social posts after you approve them. A post is checked when it's handed to Metricool, not again when Metricool posts it, so if something changes before then, change or cancel it in Metricool.
- **Access needed**: Create and schedule posts on the accounts you pick.
- **How to connect**: Connectors, Metricool.
- **Status**: Version 2.

### Canva
- **What it does**: Graphics and print pieces in your brand.
- **Access needed**: Create and edit designs.
- **How to connect**: Connectors, Canva.
- **Status**: Optional.

### LinkedIn
- **What it does**: Nothing automatic. Claude writes drafts; you post and message by hand.
- **Access needed**: None.
- **How to connect**: Not connected on purpose. LinkedIn's rules ban bots that message or connect.
- **Status**: Drafts only, always.

### YouTube, Descript, HeyGen
- **What it does**: Channel setup, editing, captions, clips and optional disclosed avatar videos in Insured Studio.
- **Access needed**: Your YouTube Studio (browser), Descript and HeyGen accounts.
- **How to connect**: Connectors for Descript and HeyGen. YouTube through the browser or Metricool.
- **Status**: Insured Studio.

## Websites

### Vercel
- **What it does**: Hosts your website on your own domain.
- **Access needed**: A Vercel account, connected from Cowork or Claude Code.
- **How to connect**: The website builder walks you through it.
- **Status**: Website builder, in Insured Growth and Insured Recruit.

### Lovable
- **What it does**: Builds your site in Lovable if you prefer it.
- **Access needed**: Your Lovable account.
- **How to connect**: Connectors, Lovable.
- **Status**: Website builder, in Insured Growth and Insured Recruit.

## Teams and paperwork

### Notion, Slack
- **What it does**: Shares notes and updates with your team.
- **Access needed**: The workspaces you pick.
- **How to connect**: Connectors.
- **Status**: Optional, for owners and teams.

### DocuSign, PandaDoc
- **What it does**: Agency paperwork like agent agreements. Never carrier applications.
- **Access needed**: Create and send envelopes. You still sign.
- **How to connect**: Connectors.
- **Status**: Optional.

### QuickBooks, Stripe
- **What it does**: Commissions, expenses and money tracking.
- **Access needed**: Read your books and payments.
- **How to connect**: Connectors.
- **Status**: Version 2.

## Carrier and licensing sites (browser only)

### Carrier e-apps (iGO, FireLight, carrier sites)
- **What it does**: Claude fills in the application fields with you watching, then stops before any signature, submit or payment step. You review every page, sign and submit.
- **Access needed**: You sign in. Claude never saves your carrier passwords.
- **How to connect**: No connector. Claude uses the browser or computer use.
- **Status**: Browser.

### Carrier agent portals
- **What it does**: Reads case status and downloads book of business reports.
- **Access needed**: You sign in.
- **How to connect**: Browser.
- **Status**: Browser.

### SureLC, NIPR
- **What it does**: Contracting and license lookups for new recruits.
- **Access needed**: You sign in.
- **How to connect**: Browser.
- **Status**: Insured Recruit.

## Tools we don't use for client outreach

### Instantly, HeyReach
- **What it does**: Bulk cold outreach.
- **Status**: Not used for clients. At most, recruiting outreach to licensed agents, and only if you choose to.

## The Insured OS account connector

- **What it does**: Brings your playbooks to Claude and quietly checks, at the start of a session, that your Insured OS account is active. It never sees your clients.
- **Access needed**: The email you paid with. There's nothing else to type or keep.
- **How to connect**: In Claude, open **Customize**, then **Connectors**, find **Insured OS account** and click **Connect**. Type the email you paid with, open the email we send you, click the link in it, then come back and say "done". If Insured OS account isn't listed, reinstall Insured OS from your account page.
- **Status**: Needed on every surface. Until it's connected, the playbooks wait. Stops, the safety checks and your own records work without it.
