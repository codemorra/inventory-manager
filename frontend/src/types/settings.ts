/** Router state of a link that opens the settings at one section. */
export interface SettingsLinkState {
  section: "sync";
  /** Whether to go on to the open conflicts. */
  conflicts: boolean;
}
