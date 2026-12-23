# Getting back in (owner locked out)

Everyone signs in at `/staff/login` with a username and password. The old admin PIN turns off by itself
once an owner has signed in that way. If no owner can sign in any more:

1. In Vercel, project `wolves-academy`, add the environment variable `RECOVERY_PIN`: 8 to 12 digits you make up.
2. Redeploy, then open `/login?recover=1` and type those digits.
3. On the Staff page, set a new password for the owner account (or make a new one).
4. Delete `RECOVERY_PIN` and redeploy. The recovery sign-in ends as soon as the variable is gone.

Anyone who knows the value has full access while the variable exists. Do not leave it set.

Not affected: coach codes (`/login?code=1`), the coach daily link and PIN, and the trials intake code.
On the laptop itself (localhost) the app still opens without signing in.
