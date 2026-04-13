-- Mail rule handler for Google Scholar alerts.
--
-- This script is invoked by a Mail.app rule whose action is "Run AppleScript".
-- For each matching message it shells out to the paper_intake worker.
--
-- Rule setup (Mail > Settings > Rules):
--   Description: Google Scholar Alerts
--   Conditions:  From contains "scholaralerts-noreply@google.com"
--   Actions:     Run AppleScript -> scholar_alerts_handler.applescript
--
-- This handler is thin on purpose: it hands each message id to the worker
-- and returns immediately so Mail is not blocked.

using terms from application "Mail"
    on perform mail action with messages theMessages for rule theRule
        set workerPath to "/Users/miyawaki/Documents/Work/tools/paper_intake/worker.py"
        set handlerLog to "/Users/miyawaki/Documents/Work/tools/paper_intake/mail_handler.log"
        repeat with m in theMessages
            try
                set mid to id of m as string
                -- Background the worker so Mail does not wait on it.
                do shell script "/usr/bin/python3 " & quoted form of workerPath & ¬
                    " --message-id " & mid & ¬
                    " >> " & quoted form of handlerLog & " 2>&1 &"
            on error errMsg
                do shell script "/bin/echo " & quoted form of ¬
                    ("[" & ((current date) as string) & "] handler error: " & errMsg) & ¬
                    " >> " & quoted form of handlerLog
            end try
        end repeat
    end perform mail action with messages
end using terms from
