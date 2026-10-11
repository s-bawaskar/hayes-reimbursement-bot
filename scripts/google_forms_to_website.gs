/**
 * Sends each Google Form response to the Hayes website.
 *
 * Setup, once per form (Application, Resignation, Contract, Agreement):
 *   1. Open the form -> three-dot menu -> Script editor.
 *   2. Paste this whole file, set FORM_TYPE below to "application",
 *      "resignation", "contract" or "agreement", and set SECRET to the same value as
 *      HAYES_FORMS_WEBHOOK_SECRET on the server.
 *   3. Run `installTrigger` once and approve the permissions it asks for.
 *   4. (Optional) Run `testSend` to push the latest response as a test.
 */
var SITE = "https://www.hayesvip.shop";
var FORM_TYPE = "application"; // application | resignation | contract | agreement
var SECRET = "PASTE-THE-SAME-SECRET-AS-THE-SERVER";

function installTrigger() {
  ScriptApp.getProjectTriggers().forEach(function (t) { ScriptApp.deleteTrigger(t); });
  ScriptApp.newTrigger("onFormSubmit")
    .forForm(FormApp.getActiveForm())
    .onFormSubmit()
    .create();
}

function onFormSubmit(e) {
  send_(e.response);
}

function testSend() {
  var responses = FormApp.getActiveForm().getResponses();
  send_(responses[responses.length - 1]);
}

/**
 * One-time import of older responses that are still undecided.
 * Set BACKFILL_SINCE to the date of the oldest response you haven't accepted
 * or rejected yet, then run `backfill`. Anything already on the site is
 * skipped, so running it twice is harmless. Responses newer than that date
 * that were already decided in Discord arrive as New and can be closed on
 * the site.
 */
var BACKFILL_SINCE = "2026-10-01"; // YYYY-MM-DD

function backfill() {
  var since = new Date(BACKFILL_SINCE + "T00:00:00+05:30");
  var sent = 0;
  var failed = 0;
  FormApp.getActiveForm().getResponses().forEach(function (response) {
    if (response.getTimestamp() < since) return;
    try {
      send_(response);
      sent++;
    } catch (error) {
      failed++;
      console.error(response.getTimestamp() + ": " + error.message);
    }
  });
  console.log("Sent " + sent + ", failed " + failed);
}

function send_(response) {
  var answers = [];
  var files = [];
  response.getItemResponses().forEach(function (item) {
    var question = item.getItem().getTitle();
    var value = item.getResponse();
    if (item.getItem().getType() === FormApp.ItemType.FILE_UPLOAD) {
      (value || []).forEach(function (fileId) {
        var file = DriveApp.getFileById(fileId);
        var blob = file.getBlob();
        files.push({
          question: question,
          filename: file.getName(),
          mime_type: blob.getContentType(),
          data: Utilities.base64Encode(blob.getBytes()),
        });
      });
      return;
    }
    answers.push({
      question: question,
      answer: Array.isArray(value) ? value.join(", ") : String(value == null ? "" : value),
    });
  });
  var email = response.getRespondentEmail();
  if (email && !answers.some(function (a) { return /email/i.test(a.question); })) {
    answers.unshift({ question: "Email", answer: email });
  }
  var result = UrlFetchApp.fetch(SITE + "/api/forms/" + FORM_TYPE, {
    method: "post",
    contentType: "application/json",
    headers: { "X-Forms-Secret": SECRET },
    payload: JSON.stringify({
      submitted_at: response.getTimestamp().toISOString(),
      answers: answers,
      files: files,
    }),
    muteHttpExceptions: true,
  });
  if (result.getResponseCode() >= 300) {
    // Throwing makes the failure show up in the script's Executions log.
    throw new Error("Site returned " + result.getResponseCode() + ": " + result.getContentText());
  }
}
