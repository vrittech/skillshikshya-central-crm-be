/**
 * Google Forms → SkillShikshya CRM (Master class leads).
 *
 * A standalone Apps Script project (script.google.com), run under an account
 * that can edit every form listed below. Each new answer is posted to the
 * CRM's public lead intake. A phone number the CRM already has gets an
 * enquiry for the course instead of a second lead, so sending twice is safe.
 *
 * Setup, once:
 *  1. Project Settings → Script properties → add CRM_FORM_KEY with the form key.
 *  2. Run install() and allow access. It watches every form in FORMS.
 *  3. Run sendOldAnswers() to send the answers the forms already have.
 *
 * Another form later: add it to FORMS, then run install() and sendOldAnswers().
 */

const CRM_URL = 'https://leads.skillshikshya.com/api/public/lead-intake/';
const WORKSPACE = 'masterclass';

// One entry per form. `source` is the lead source in the CRM (made there if it
// doesn't exist yet). Questions are found by their title (case and spaces at
// the ends don't matter). `answers` go on the enquiry as "Label: answer".
const FORMS = [
  {
    id: '16NxM8gs97ohSZ5nLEuwn0OVzk28yz99T_4vboFHv67w', // 7-Day Content Creation Masterclass Enquiry
    course: 'Content Creation Masterclass',
    source: 'Tiktok Form - Saunak',
    name: 'Full Name',
    phone: 'Phone Number',
    email: 'Email',
    heard: 'How did you hear about us?',
    answers: { 'Skill level': 'Current Skill Level', Goal: "What's your biggest goal?" },
  },
  {
    id: '1m71-uP2GB7MUuBXEUz8llYitdUU-dzdYFHzX1pcr7jc', // Powerful Public Speaking Masterclass – Registration Form
    course: 'Powerful Public Speaking Masterclass: Speak, Connect & Influence',
    source: 'Google Form - Manoj',
    name: 'Name',
    phone: 'Phone number',
    email: null, // Google collects the email itself on this form
    address: 'Address',
    heard: 'How did you hear about us?',
    answers: {},
  },
];

/** Watch every form in FORMS. Safe to run again. */
function install() {
  ScriptApp.getProjectTriggers()
    .filter((t) => t.getHandlerFunction() === 'onSubmit')
    .forEach((t) => ScriptApp.deleteTrigger(t));
  FORMS.forEach((form) => {
    ScriptApp.newTrigger('onSubmit').forForm(form.id).onFormSubmit().create();
    console.log('Watching ' + FormApp.openById(form.id).getTitle());
  });
}

/** Runs on each new answer. A failure throws, so Google emails you about it. */
function onSubmit(e) {
  const form = FORMS.find((f) => f.id === e.source.getId());
  if (!form) return;
  send_(form, e.response);
}

/** Send every answer the forms already have. Safe to run again. */
function sendOldAnswers() {
  FORMS.forEach((form) => {
    const responses = FormApp.openById(form.id).getResponses();
    const count = { added: 0, known: 0, failed: 0 };
    responses.forEach((response) => {
      try {
        const status = send_(form, response);
        if (status === 201) count.added++;
        else count.known++;
      } catch (err) {
        count.failed++;
        console.error(String(err));
      }
    });
    console.log(form.course + ': ' + responses.length + ' answers, ' + count.added + ' new leads, '
      + count.known + ' already in the CRM, ' + count.failed + ' failed');
  });
}

function send_(form, response) {
  const key = PropertiesService.getScriptProperties().getProperty('CRM_FORM_KEY');
  if (!key) throw new Error('Add CRM_FORM_KEY in Project Settings → Script properties.');

  const byTitle = {};
  response.getItemResponses().forEach((item) => {
    const answer = item.getResponse();
    byTitle[norm_(item.getItem().getTitle())] = Array.isArray(answer) ? answer.join(', ') : String(answer || '');
  });
  const get = (title) => (title ? (byTitle[norm_(title)] || '').trim() : '');

  const answers = Object.keys(form.answers)
    .map((label) => [label, get(form.answers[label])])
    .filter(([, value]) => value)
    .map(([label, value]) => label + ': ' + value)
    .join('\n');

  const payload = {
    workspace: WORKSPACE,
    source_name: form.source,
    course_interests: form.course,
    name: get(form.name),
    phone_number: get(form.phone),
    email: form.email ? get(form.email) : (response.getRespondentEmail() || ''),
    address: get(form.address),
    heard_from: get(form.heard),
    answers: answers,
    submitted_at: response.getTimestamp().toISOString(),
  };

  const reply = UrlFetchApp.fetch(CRM_URL, {
    method: 'post',
    contentType: 'application/json',
    headers: { 'X-Intake-Token': key },
    payload: JSON.stringify(payload),
    muteHttpExceptions: true,
  });
  const status = reply.getResponseCode();
  if (status !== 200 && status !== 201) {
    throw new Error('CRM said ' + status + ' for the answer sent ' + payload.submitted_at + ': '
      + reply.getContentText().slice(0, 300));
  }
  return status;
}

function norm_(text) {
  return String(text || '').trim().toLowerCase();
}
