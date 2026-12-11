// Signed-in user profile derivation.
//
// The backend account payload currently contains only `id` and `email`.
// Display name and initials are therefore derived from the account's own
// email address. If a payload ever carries explicit profile fields
// (a real display name, an HTTPS avatar URL, or an auth provider such as
// Google), those genuine values win. Nothing here invents an identity:
// no name, picture, or provider is shown unless the authenticated
// account actually provides it.

const NAME_KEYS = ["display_name", "displayName", "name", "full_name", "fullName"];

function cleanString(value) {
  return typeof value === "string" ? value.trim() : "";
}

function titleCaseToken(token) {
  if (!token) return "";
  return token.charAt(0).toUpperCase() + token.slice(1).toLowerCase();
}

export function emailLocalPart(user) {
  const email = cleanString(user?.email);
  const local = email.split("@")[0] || "";
  // Drop any "+tag" suffix: it is routing metadata, not part of the name.
  return local.split("+")[0].trim();
}

export function displayNameForUser(user) {
  if (!user || typeof user !== "object") return "Account";

  for (const key of NAME_KEYS) {
    const value = cleanString(user[key]);
    if (value) return value;
  }
  const given = cleanString(user.given_name);
  const family = cleanString(user.family_name);
  if (given || family) return `${given} ${family}`.trim();

  const tokens = emailLocalPart(user)
    .split(/[._-]+/)
    .map((token) => token.trim())
    .filter(Boolean)
    .map(titleCaseToken);
  return tokens.length ? tokens.join(" ") : "Account";
}

export function initialsForUser(user) {
  const name = displayNameForUser(user);
  const words = name
    .split(/\s+/)
    .map((word) => word.replace(/[^A-Za-z0-9]/g, ""))
    .filter(Boolean);
  if (words.length >= 2) {
    return (words[0].charAt(0) + words[1].charAt(0)).toUpperCase();
  }
  if (words.length === 1) {
    return words[0].slice(0, 2).toUpperCase();
  }
  const seed = emailLocalPart(user).replace(/[^A-Za-z0-9]/g, "");
  return seed ? seed.slice(0, 2).toUpperCase() : "?";
}

const AVATAR_KEYS = [
  "avatar_url",
  "avatarUrl",
  "picture",
  "profile_picture_url",
  "image",
];

export function avatarUrlForUser(user) {
  if (!user || typeof user !== "object") return null;
  for (const key of AVATAR_KEYS) {
    const raw = cleanString(user[key]);
    if (!raw) continue;
    try {
      const parsed = new URL(raw);
      // Only HTTPS avatars: never mixed-content or credential-bearing URLs.
      if (parsed.protocol === "https:" && !parsed.username && !parsed.password) {
        return parsed.href;
      }
    } catch {
      // Not a URL: ignore this field and keep looking.
    }
  }
  return null;
}

export function providerLabelForUser(user) {
  const provider = cleanString(user?.provider || user?.auth_provider).toLowerCase();
  if (!provider) return null;
  if (provider === "google") return "Google account";
  return `${provider.charAt(0).toUpperCase()}${provider.slice(1)} account`;
}

export function avatarHueForUser(user) {
  const seed = cleanString(user?.email) || String(user?.id ?? "");
  let hash = 5381;
  for (let i = 0; i < seed.length; i += 1) {
    hash = ((hash << 5) + hash + seed.charCodeAt(i)) >>> 0;
  }
  return hash % 360;
}
