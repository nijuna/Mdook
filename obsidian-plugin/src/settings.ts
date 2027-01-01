import { MdookPluginSettings } from "./types";

export const DEFAULT_SETTINGS: MdookPluginSettings = {
  mdookPath: "",
  defaultOutputFolder: "Books",
  promptForOutputFolder: false,
  defaultProfile: "auto",
  defaultOutputMode: "vault",
  defaultCoreOnly: false,
  openIndexAfterConversion: true,
  enableAiReview: false,
  aiBaseUrl: "",
  aiApiKey: "",
  aiModel: "gpt-4o-mini",
};
