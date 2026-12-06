# Roadmap

This is a nonbinding list of possible follow-up work. Items are not implemented or guaranteed until they are added to the application and covered by tests.

## Near term

- Verify YouTube, Instagram, and Facebook authorization against eligible developer apps, documenting which provider permissions and account types are required.
- Improve connected-account identity details only where providers expose them through approved read scopes.
- Expand mocked API-response tests for missing metrics, provider errors, and token expiry.
- Improve release packaging and local installation documentation.

## Later, subject to project scope

- Revisit the Etsy CSV workflow with representative, privacy-safe exports; keep it hidden until end-to-end testing is complete.
- Revisit TikTok only after an HTTPS deployment and provider approval path are available.
- Evaluate whether the existing attribution helper should become an explicit user-facing feature, with transparent formulas and a clear statement that correlation does not prove causation.
- Design authentication, data isolation, encrypted token storage, HTTPS, retention, and threat modeling before considering a hosted or multi-user version.

## Explicitly out of scope for the current prototype

- Publishing posts, editing social content, changing shop listings or prices, or making decisions on a creator's behalf.
- Scraping websites or using undocumented interfaces to bypass provider access restrictions.
- Treating synthetic example values as a user's real account data.
