// Standalone private Apps Script. Enable the advanced Gmail service (v1).
// Set CALLBACK_URL, SUBSCRIPTION_ID and ACCOUNT_ID in Script Properties.
function installMessageEvents() {
  scanInbox();
  if (!ScriptApp.getProjectTriggers().some(t => t.getHandlerFunction() === 'scanInbox')) {
    ScriptApp.newTrigger('scanInbox').timeBased().everyMinutes(5).create();
  }
}

function scanInbox() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(1000)) return;
  try {
    const store = PropertiesService.getScriptProperties();
    const { CALLBACK_URL: url, SUBSCRIPTION_ID: subscriptionId, ACCOUNT_ID: accountId, cursor } =
      store.getProperties();
    if (!/^https:\/\/[a-zA-Z0-9.-]+(:\d+)?\/callbacks\/gmail\/[\w-]+\/[\w-]{32,128}$/.test(url) ||
        ![accountId, subscriptionId].every(v => v && /^[\w-]{1,128}$/.test(v))) {
      throw new Error('Check the HTTPS Gmail CALLBACK_URL, SUBSCRIPTION_ID and ACCOUNT_ID.');
    }

    const profile = Gmail.Users.getProfile('me', {fields:'emailAddress,historyId'});
    if (!profile.emailAddress || !/^\d+$/.test(profile.historyId)) throw new Error('Check Gmail access.');
    const identity = JSON.stringify([profile.emailAddress, subscriptionId, accountId]);
    const source = Utilities.base64EncodeWebSafe(Utilities.computeDigest(
      Utilities.DigestAlgorithm.SHA_256, identity, Utilities.Charset.UTF_8));
    const save = state => store.setProperty('cursor', JSON.stringify({source, ...state}));
    if (!cursor) {
      save({start:profile.historyId});
      return;
    }
    let state = JSON.parse(cursor);
    if (state.source !== source || !/^\d+$/.test(state.start)) {
      throw new Error('Mailbox or subscription changed. Review the settings before resetting the cursor.');
    }
    let delivered = 0;
    for (let page = 0; page < 4; page++) {
      const options = {startHistoryId:state.start, historyTypes:['messageAdded'], labelId:'INBOX',
        maxResults:25, fields:'history(id,messagesAdded(message(id,threadId,labelIds))),historyId,nextPageToken'};
      if (state.token) options.pageToken = state.token;
      // A stale history ID fails here. Never silently skip to the present.
      const result = Gmail.Users.History.list('me', options);
      if (!/^\d+$/.test(result.historyId)) throw new Error('Missing Gmail history ID.');
      let resume = state.after;
      for (const record of result.history || []) {
        for (const {message} of record.messagesAdded || []) {
          if (!message || ![message.id, message.threadId].every(id => id && /^[\w-]{1,512}$/.test(id))) {
            throw new Error('Missing Gmail message or thread ID.');
          }
          if (resume) {
            if (resume === message.id) resume = null;
            continue;
          }
          if (message.labelIds && !message.labelIds.includes('INBOX')) continue;
          // Keep the entire body stable on retry; the callback is unsigned.
          const payload = JSON.stringify({subscriptionId, accountId, change:'received',
            id:message.id, threadId:message.threadId, eventId:message.id});
          let ok = false;
          try {
            ok = UrlFetchApp.fetch(url, {method:'post', contentType:'application/json', payload,
              followRedirects:false, muteHttpExceptions:true}).getResponseCode() === 200;
          } catch (_) { /* A transport exception can include the secret URL. */ }
          if (!ok) throw new Error('Gmail callback failed. The next scan will retry.');
          state.after = message.id;
          save(state);
          if (++delivered === 25) return;
        }
      }
      if (resume) throw new Error('History page changed. Review the last delivery before resuming.');
      state = result.nextPageToken ? {start:state.start, token:result.nextPageToken} : {start:result.historyId};
      save(state);
      if (!state.token) return;
    }
  } finally {
    lock.releaseLock();
  }
}
