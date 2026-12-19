// EAS ignores git-ignored files, so on EAS the Firebase config arrives as a file env var.
module.exports = ({ config }) => ({
  ...config,
  android: { ...config.android, googleServicesFile: process.env.GOOGLE_SERVICES_JSON ?? "./google-services.json" },
});
