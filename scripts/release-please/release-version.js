/**
 * The version a release carries; release-please's types leave it optional.
 *
 * @template Version
 * @param {{version?: Version}} release
 * @param {string | undefined} name what the release is of
 * @returns {Version}
 */
export function releaseVersion(release, name) {
  if (!release.version) throw new Error(`release-please gave the release of ${name} no version`);
  return release.version;
}
