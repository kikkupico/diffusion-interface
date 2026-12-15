;;; diffusion.el --- Emacs front end for Diffusion Interface  -*- lexical-binding: t; -*-

;; Version: 0.1.0
;; Package-Requires: ((emacs "27.1"))
;; Keywords: tools, wp
;; URL: https://github.com/kikkupico/diffusion-interface
;; SPDX-License-Identifier: MIT

;;; Commentary:

;; An Emacs client for the Diffusion Interface server.  It does what the
;; browser page does: you edit the page in a buffer, press C-c C-c (✦) to
;; have your agent refine the whole page in one pass, and browse the
;; branching version tree.  The server and the agent bridge are unchanged;
;; start them as usual (the skill does it, and opens this page for you when
;; started with `start_server.sh --ui emacs'), or by hand:
;;
;;   M-x diffusion          open the active document of the server at `diffusion-url'
;;
;; The server stores pages as HTML.  By default you edit them as Org
;; (`diffusion-format'), or as Markdown; pandoc converts in both directions.  A
;; page you haven't edited is never converted back, so the agent's HTML
;; stays as it wrote it.
;;
;; The page buffer uses `org-mode', `markdown-mode' (or `text-mode') or
;; `mhtml-mode', with `diffusion-page-mode' on top:
;;
;;   C-x C-s   save hand edits (a draft on top of the current version)
;;   C-c C-c   ✦ diffuse: refine the whole page in one pass (cancels if running).
;;             In Org, C-c C-c keeps its Org meaning in tables, lists, source
;;             blocks and keywords.
;;   C-c _     prefix for everything else (C-c _ C-h lists them):
;;     c ✦   k cancel   t version tree   d diff with parent   r another take
;;     v save edits as a version   ; comment on region   l list comments
;;     o open document   n new document   p preview   g reload   f format
;;
;; `//' lines typed on the page steer the next pass, exactly as in the browser.

;;; Code:

(require 'url)
(require 'url-http)
(require 'json)
(require 'subr-x)
(require 'diff)
(require 'cl-lib)
(require 'seq)
(require 'xml)
(require 'mhtml-mode)
(require 'shr)

(defgroup diffusion nil
  "Emacs front end for Diffusion Interface."
  :group 'tools
  :prefix "diffusion-")

(defcustom diffusion-url "http://localhost:8765"
  "Base URL of the Diffusion Interface server, without a trailing slash."
  :type 'string)

(defcustom diffusion-format 'org
  "How the page is edited in Emacs.  The server always stores HTML.
`markdown' and `org' need pandoc (see `diffusion-pandoc-program');
`html' edits the stored HTML directly."
  :type '(choice (const :tag "Markdown" markdown)
                 (const :tag "Org" org)
                 (const :tag "HTML" html)))

(defcustom diffusion-pandoc-program "pandoc"
  "The pandoc executable, used to convert pages to and from HTML."
  :type 'string)

(defcustom diffusion-poll-seconds 25
  "How long each long-poll for server changes may wait."
  :type 'integer)

(defvar url-http-end-of-headers)
(defvar url-http-response-status)

;;;; State

(defvar diffusion--state nil "Last full snapshot from the server (an alist).")
(defvar diffusion--since nil "Last seen state_version.")
(defvar diffusion--server-id nil "Server id, to notice restarts.")
(defvar diffusion--poll-buffer nil "Process buffer of the long-poll in flight.")
(defvar diffusion--watched-job nil "Id of the job started from this Emacs.")
(defvar diffusion--last-error nil)

(defconst diffusion--page-buffer "*diffusion*")
(defconst diffusion--tree-buffer "*diffusion-tree*")

(defvar-local diffusion--node-id nil "Id of the version shown in this page buffer.")
(defvar-local diffusion--shown-html nil "Server HTML this page buffer was last loaded from.")

;;;; HTTP

(defun diffusion--parse-response (buffer)
  "Return the JSON body of url.el response BUFFER, signalling on HTTP errors."
  (with-current-buffer buffer
    (let* ((status url-http-response-status)
           (body (decode-coding-string
                  (buffer-substring-no-properties
                   (1+ (or url-http-end-of-headers (point-min))) (point-max))
                  'utf-8))
           (data (condition-case nil
                     (json-parse-string body :object-type 'alist :array-type 'list
                                        :null-object nil :false-object nil)
                   (error nil))))
      (when (or (null status) (>= status 400))
        (error "Diffusion server: %s"
               (or (alist-get 'error data) (format "HTTP %s" status))))
      data)))

(defun diffusion--request-args (method body)
  "Bindings for a url.el request with METHOD and JSON BODY."
  (list method
        '(("Content-Type" . "application/json"))
        (and body (encode-coding-string (json-encode body) 'utf-8))))

(defun diffusion--api (path &optional body)
  "Call the server at PATH synchronously; POST BODY as JSON when non-nil.
Returns the parsed response.  Any \"state\" in it is rendered."
  (pcase-let ((`(,url-request-method ,url-request-extra-headers ,url-request-data)
               (diffusion--request-args (if body "POST" "GET") body)))
    (let ((buf (condition-case err
                   (url-retrieve-synchronously (concat diffusion-url path) t nil 30)
                 (error (user-error "Can't reach %s (%s).  Is the server running?"
                                    diffusion-url (error-message-string err))))))
      (unless buf (user-error "No answer from %s" diffusion-url))
      (unwind-protect
          (let ((data (diffusion--parse-response buf)))
            (when-let ((state (alist-get 'state data)))
              (diffusion--accept-state state))
            data)
        (kill-buffer buf)))))

(defun diffusion--post (path body)
  "POST BODY to PATH.  BODY nil is sent as an empty object."
  (diffusion--api path (or body (make-hash-table))))

;;;; Long-poll

(defun diffusion--poll ()
  "Start one long-poll for server changes unless one is in flight."
  (when (and (get-buffer diffusion--page-buffer)
             (not (buffer-live-p diffusion--poll-buffer)))
    (let ((url-request-method "GET")
          (url-request-extra-headers nil)
          (url (format "%s/api/state?since=%s&wait=%s"
                       diffusion-url (or diffusion--since -1) diffusion-poll-seconds)))
      (setq diffusion--poll-buffer
            (condition-case nil
                (url-retrieve url #'diffusion--poll-done nil t t)
              (error (run-at-time 3 nil #'diffusion--poll) nil))))))

(defun diffusion--poll-done (status)
  "Handle a long-poll answer with url.el STATUS, then poll again."
  (let ((buf (current-buffer)) (delay 0))
    (setq diffusion--poll-buffer nil)
    (condition-case err
        (if (plist-get status :error)
            (setq delay 3)
          (let ((data (diffusion--parse-response buf)))
            (cond
             ((not (equal (alist-get 'server_id data) diffusion--server-id))
              ;; Restarted server: its state_version started over.
              (setq diffusion--since nil)
              (diffusion--accept-state (diffusion--api "/api/state")))
             ((alist-get 'unchanged data))
             (t (diffusion--accept-state data)))))
      (error (setq delay 3)
             (unless (equal diffusion--last-error (error-message-string err))
               (setq diffusion--last-error (error-message-string err))
               (message "diffusion: %s" diffusion--last-error))))
    (when (buffer-live-p buf) (kill-buffer buf))
    (if (> delay 0)
        (run-at-time delay nil #'diffusion--poll)
      (diffusion--poll))))

;;;; Reading the state

(defun diffusion--nodes () (alist-get 'nodes diffusion--state))
(defun diffusion--node (id) (and id (alist-get (intern id) (diffusion--nodes))))
(defun diffusion--active-id () (alist-get 'active_node_id diffusion--state))
(defun diffusion--root-id () (alist-get 'root_id diffusion--state))

(defun diffusion--display-text (node)
  "What the page shows for NODE: its draft, else its content, else its seed."
  (let ((draft (alist-get 'draft node)))
    (or draft
        (let ((c (alist-get 'content node)))
          (and c (not (string-empty-p c)) c))
        (alist-get 'seed_outline node)
        "")))

(defun diffusion--running-job ()
  "The newest pending or denoising job, if any."
  (car (sort (seq-filter (lambda (j) (member (alist-get 'status j) '("pending" "denoising")))
                         (mapcar #'cdr (alist-get 'jobs diffusion--state)))
             (lambda (a b) (> (alist-get 'created_at a) (alist-get 'created_at b))))))

(defun diffusion--node-name (node)
  (let ((v (format "v%s" (alist-get 'version_num node)))
        (label (alist-get 'label node)))
    (cond ((or (null label) (string-empty-p label)) v)
          ((string-prefix-p v label) label)
          (t (concat v " · " label)))))

;;;; Accepting a new state

(defun diffusion--accept-state (state)
  "Store STATE and refresh the page and tree buffers.
A poll answer can arrive while a synchronous request is in flight, so a
snapshot older than the one already held is ignored."
  (unless (and diffusion--since
               (equal (alist-get 'server_id state) diffusion--server-id)
               (< (alist-get 'state_version state) diffusion--since))
    (diffusion--accept-newer-state state)))

(defun diffusion--accept-newer-state (state)
  (setq diffusion--state state
        diffusion--since (alist-get 'state_version state)
        diffusion--server-id (alist-get 'server_id state)
        diffusion--last-error nil)
  (diffusion--report-job)
  (when-let ((page (get-buffer diffusion--page-buffer)))
    (with-current-buffer page (diffusion--refresh-page)))
  (when-let ((tree (get-buffer diffusion--tree-buffer)))
    (with-current-buffer tree (diffusion-tree-refresh))))

(defun diffusion--report-job ()
  "Tell the user how the job started from Emacs ended."
  (when-let* ((id diffusion--watched-job)
              (job (alist-get (intern id) (alist-get 'jobs diffusion--state))))
    (pcase (alist-get 'status job)
      ("completed"
       (setq diffusion--watched-job nil)
       (message "✦ %s" (diffusion--node-name
                        (diffusion--node (alist-get 'result_node_id job)))))
      ("error"
       (setq diffusion--watched-job nil)
       (message "✦ failed: %s" (alist-get 'error job)))
      ("cancelled"
       (setq diffusion--watched-job nil)
       (message "✦ cancelled")))))

(defun diffusion--refresh-page (&optional force)
  "Show the active version, unless that would throw away unsaved edits.
With FORCE, replace the buffer regardless."
  (let* ((id (diffusion--active-id))
         (node (diffusion--node id))
         (html (diffusion--display-text node)))
    (cond
     ((and (not force) (buffer-modified-p))
      (unless (equal id diffusion--node-id)
        (message "diffusion: %s is now active; C-c _ g loads it (drops your unsaved edits)"
                 (diffusion--node-name node))))
     ((and (not force) (equal id diffusion--node-id) (equal html diffusion--shown-html)))
     (t
      (let ((text (condition-case err
                      (diffusion--from-html html)
                    (error (message "diffusion: showing raw HTML: %s" (error-message-string err))
                           html)))
            (pos (point))
            (inhibit-read-only t))
        (erase-buffer)
        (insert text)
        (goto-char (min pos (point-max)))
        (setq diffusion--node-id id
              diffusion--shown-html html)
        (set-buffer-modified-p nil))))
    (force-mode-line-update)))

(defun diffusion--header-line ()
  (let* ((node (diffusion--node diffusion--node-id))
         (job (diffusion--running-job))
         (agent (alist-get 'agent diffusion--state)))
    (concat
     " " (or (alist-get 'title node) "Untitled")
     "  ·  " (diffusion--node-name node)
     (if (alist-get 'draft node) "  ·  edited" "")
     (if job (format "  ·  ✦ %s" (or (alist-get 'stage_label job) "diffusing…")) "")
     (cond ((alist-get 'live_session agent) "  ·  agent ●")
           ((alist-get 'fallback_backends agent) "  ·  fallback")
           (t "  ·  no agent ○")))))

;;;; Page buffer

(defvar diffusion-command-map
  (let ((map (make-sparse-keymap)))
    (define-key map "c" #'diffusion-diffuse)
    (define-key map "k" #'diffusion-cancel)
    (define-key map "t" #'diffusion-tree)
    (define-key map "d" #'diffusion-diff)
    (define-key map "r" #'diffusion-reroll)
    (define-key map "v" #'diffusion-save-as-version)
    (define-key map ";" #'diffusion-comment)
    (define-key map "l" #'diffusion-comments)
    (define-key map "o" #'diffusion-open-document)
    (define-key map "n" #'diffusion-new-document)
    (define-key map "p" #'diffusion-preview)
    (define-key map "g" #'diffusion-revert)
    (define-key map "f" #'diffusion-set-format)
    map)
  "Diffusion commands, under C-c _ in the page.
Org and Markdown use nearly every C-c C-<letter> key, so they live here.")
(fset 'diffusion-command-map diffusion-command-map)

(defvar diffusion-page-mode-map
  (let ((map (make-sparse-keymap)))
    (define-key map (kbd "C-c C-c") #'diffusion-diffuse-dwim)
    (define-key map (kbd "C-c _") 'diffusion-command-map)
    map))

(define-minor-mode diffusion-page-mode
  "Minor mode for the Diffusion Interface page.

\\{diffusion-page-mode-map}
\\{diffusion-command-map}"
  :lighter " ✦"
  :keymap diffusion-page-mode-map
  (if diffusion-page-mode
      (progn
        (visual-line-mode 1)
        (setq header-line-format '(:eval (diffusion--header-line)))
        (add-hook 'write-contents-functions #'diffusion--write nil t)
        (add-hook 'kill-buffer-hook #'diffusion--stop-poll nil t))
    (setq header-line-format nil)
    (remove-hook 'write-contents-functions #'diffusion--write t)
    (remove-hook 'kill-buffer-hook #'diffusion--stop-poll t)))

(defun diffusion--major-mode ()
  "The major mode for pages in `diffusion-format'."
  (pcase diffusion-format
    ('org #'org-mode)
    ('markdown (cond ((fboundp 'gfm-mode) #'gfm-mode)
                     ((fboundp 'markdown-mode) #'markdown-mode)
                     (t #'text-mode)))
    (_ #'mhtml-mode)))

(defun diffusion--setup-page (buf)
  "Put BUF in the major mode for `diffusion-format', with `diffusion-page-mode'."
  (with-current-buffer buf
    (let ((mode (diffusion--major-mode)))
      (unless (and (eq major-mode mode) diffusion-page-mode)
        (funcall mode)
        (diffusion-page-mode 1)))))

(defun diffusion--stop-poll ()
  (when (buffer-live-p diffusion--poll-buffer)
    (let ((proc (get-buffer-process diffusion--poll-buffer)))
      (when proc (delete-process proc)))
    (kill-buffer diffusion--poll-buffer))
  (setq diffusion--poll-buffer nil))

;;;###autoload
(defun diffusion (&optional url)
  "Open the active Diffusion Interface document.
With a prefix argument, ask for the server URL first."
  (interactive (list (and current-prefix-arg
                          (read-string "Server URL: " diffusion-url))))
  (when url (setq diffusion-url (string-remove-suffix "/" url)))
  (let ((buf (get-buffer-create diffusion--page-buffer)))
    (diffusion--check-pandoc)
    (diffusion--setup-page buf)
    (diffusion--accept-state (diffusion--api "/api/state"))
    (with-current-buffer buf (diffusion--refresh-page t))
    (pop-to-buffer-same-window buf)
    (diffusion--poll)))

(defun diffusion--page ()
  (or (get-buffer diffusion--page-buffer)
      (user-error "No diffusion page; run M-x diffusion")))

;;;; Converting between HTML and the editing format

(defun diffusion--pandoc-format ()
  (pcase diffusion-format ('markdown "gfm") ('org "org")))

(defun diffusion--check-pandoc ()
  (unless (or (eq diffusion-format 'html) (executable-find diffusion-pandoc-program))
    (user-error "Editing as %s needs pandoc; install it or set `diffusion-format' to html"
                diffusion-format)))

(defun diffusion--pandoc (text from to)
  "Convert TEXT from pandoc format FROM to TO."
  (diffusion--check-pandoc)
  (let ((err (make-temp-file "diffusion-pandoc")))
    (unwind-protect
        (with-temp-buffer
          (insert text)
          (let* ((coding-system-for-read 'utf-8)
                 (coding-system-for-write 'utf-8)
                 (status (call-process-region (point-min) (point-max) diffusion-pandoc-program
                                              t (list t err) nil
                                              "-f" (concat from (if (equal from "gfm") "-gfm_auto_identifiers"
                                                                   "-auto_identifiers"))
                                              "-t" to "--wrap=none"
                                              ;; Plain <pre><code> for the agent, not highlighting spans.
                                              (if (equal to "html") "--no-highlight" "--quiet"))))
            (unless (eql status 0)
              (error "pandoc failed: %s"
                     (with-temp-buffer (insert-file-contents err) (string-trim (buffer-string)))))
            (buffer-string)))
      (delete-file err))))

(defun diffusion--html-p (text)
  (string-match-p "</?[a-zA-Z][^>]*>" text))

(defun diffusion--from-html (html)
  "The server's HTML as text in `diffusion-format'.  Plain text (a seed typed
as notes) is shown as it is."
  (if (or (eq diffusion-format 'html) (not (diffusion--html-p html)))
      html
    (diffusion--pandoc html "html" (diffusion--pandoc-format))))

(defun diffusion--to-html (text)
  "TEXT in `diffusion-format' as HTML for the server."
  (if (eq diffusion-format 'html)
      text
    (string-trim (diffusion--pandoc (diffusion--protect-comment-lines text)
                                    (diffusion--pandoc-format) "html"))))

(defun diffusion--protect-comment-lines (text)
  "Make each `//' or `>>' steering line of TEXT its own HTML paragraph.
Otherwise Markdown joins it to the paragraph above (so the server can't
find it) and reads `>>' as a quote.  Lines in code blocks are left alone."
  (let ((org (eq diffusion-format 'org)) in-code out)
    (dolist (line (split-string text "\n"))
      (cond
       ((if org
            (string-match-p "\\`[ \t]*#\\+\\(begin\\|end\\)_" line)
          (string-match-p "\\`[ \t]*\\(```\\|~~~\\)" line))
        (setq in-code (if org
                          (let ((case-fold-search t))
                            (string-match-p "begin_" line))
                        (not in-code)))
        (push line out))
       ((and (not in-code) (string-match-p "\\`[ \t]*\\(//\\|>>\\)" line))
        (let ((p (format "<p>%s</p>" (xml-escape-string (string-trim line)))))
          (push (if org (concat "#+HTML: " p) (concat "\n" p "\n")) out)))
       (t (push line out))))
    (string-join (nreverse out) "\n")))

(defun diffusion--plain-text (text)
  "TEXT with HTML tags removed, one line per block."
  (if (not (string-match-p "</?[a-zA-Z][^>]*>" text))
      (string-trim text)
    (with-temp-buffer
      (insert text)
      (goto-char (point-min))
      (while (re-search-forward
              "<br\\s-*/?>\\|</?\\(p\\|div\\|li\\|h[1-6]\\|blockquote\\|pre\\|tr\\|ul\\|ol\\|table\\)\\b[^>]*>" nil t)
        (replace-match "\n"))
      (goto-char (point-min))
      (while (re-search-forward "<[^>]+>" nil t) (replace-match ""))
      (string-trim (replace-regexp-in-string
                    "\n\\s-*\n+" "\n"
                    (xml-substitute-special (buffer-string)))))))

(defun diffusion--write ()
  "Save the page buffer's text as a draft of its version.  Used on C-x C-s."
  (diffusion--save-edits)
  (message "Saved hand edits to %s" (diffusion--node-name (diffusion--node diffusion--node-id)))
  t)

(defun diffusion--save-edits ()
  "Send unsaved edits in the page buffer to the server."
  (with-current-buffer (diffusion--page)
    (when (buffer-modified-p)
      (let ((html (diffusion--to-html
                   (buffer-substring-no-properties (point-min) (point-max)))))
        (setq diffusion--shown-html html)
        (set-buffer-modified-p nil)
        (diffusion--post "/api/node/update"
                         `((node_id . ,diffusion--node-id)
                           (content . ,html)
                           (seed_outline . ,(diffusion--plain-text html))))))))

;;;; Commands

(defun diffusion-diffuse ()
  "✦ Refine the whole page in one pass.  Cancels the pass if one is running."
  (interactive)
  (if (diffusion--running-job)
      (diffusion-cancel)
    (with-current-buffer (diffusion--page)
      (when (string-empty-p (string-trim (buffer-string)))
        (user-error "Write some notes first"))
      ;; Saved edits become the version's draft, which the server feeds to the
      ;; pass; an untouched page goes in as the HTML the agent wrote.
      (diffusion--save-edits)
      (diffusion--start-job `((parent_id . ,diffusion--node-id))))))

(defvar diffusion--org-own-contexts
  '(table table-row table-cell item plain-list src-block inline-src-block babel-call
    inline-babel-call keyword clock footnote-definition footnote-reference
    statistics-cookie latex-fragment property-drawer node-property timestamp)
  "Org elements where C-c C-c keeps its Org meaning.")

(declare-function org-element-context "org-element")
(declare-function org-element-type "org-element")
(declare-function org-element-property "org-element")
(declare-function org-ctrl-c-ctrl-c "org")

(defun diffusion-diffuse-dwim ()
  "✦ Diffuse, except where Org gives C-c C-c a meaning of its own."
  (interactive)
  (if (and (derived-mode-p 'org-mode)
           (cl-loop for e = (org-element-context) then (org-element-property :parent e)
                    while e
                    thereis (memq (org-element-type e) diffusion--org-own-contexts)))
      (call-interactively #'org-ctrl-c-ctrl-c)
    (diffusion-diffuse)))

(defun diffusion-set-format (format)
  "Edit the page as FORMAT from now on: markdown, org or html."
  (interactive
   (list (intern (completing-read (format "Edit as (now %s): " diffusion-format)
                                  '("markdown" "org" "html") nil t))))
  (diffusion--save-edits)
  (setq diffusion-format format)
  (diffusion--check-pandoc)
  (let ((buf (diffusion--page)))
    (diffusion--setup-page buf)
    (with-current-buffer buf (diffusion--refresh-page t)))
  (message "Editing as %s" format))

(defun diffusion--start-job (body)
  (let ((data (diffusion--post "/api/generate" body)))
    (setq diffusion--watched-job (alist-get 'id (alist-get 'job data)))
    (message "✦ diffusing… %s"
             (if (alist-get 'live_session (alist-get 'agent diffusion--state))
                 "" "(no live agent: is agent_bridge.py listening?)"))))

(defun diffusion-cancel ()
  "Cancel the running pass."
  (interactive)
  (if-let ((job (diffusion--running-job)))
      (progn (diffusion--post "/api/job/cancel" `((job_id . ,(alist-get 'id job))))
             (message "Cancelling…"))
    (message "Nothing is running")))

(defun diffusion-revert ()
  "Reload the active version from the server, dropping unsaved edits."
  (interactive)
  (with-current-buffer (diffusion--page)
    (when (or (not (buffer-modified-p))
              (yes-or-no-p "Drop your unsaved edits? "))
      (diffusion--accept-state (diffusion--api "/api/state"))
      (diffusion--refresh-page t))))

(defun diffusion-select (id)
  "Make version ID the active one and show it."
  (with-current-buffer (diffusion--page)
    (when (and (buffer-modified-p) (not (equal id diffusion--node-id)))
      (diffusion--save-edits)))
  (diffusion--post "/api/node/select" `((node_id . ,id))))

(defun diffusion-save-as-version ()
  "Save the page's hand edits as a new version branching from this one."
  (interactive)
  (with-current-buffer (diffusion--page)
    (diffusion--save-edits)
    (let ((node (diffusion--node diffusion--node-id)))
      (when (equal diffusion--node-id (diffusion--root-id))
        (user-error "v0 is your seed page: edits are saved into it directly"))
      (unless (alist-get 'draft node)
        (user-error "No hand edits to save"))
      (diffusion--post "/api/node/fork"
                       `((parent_id . ,diffusion--node-id)
                         (content . ,(alist-get 'draft node))
                         (from_draft . t)
                         (diff_summary . "Hand edits saved as a version")))
      (message "Saved as a new version"))))

(defun diffusion-reroll (&optional id)
  "↻ Diffuse the same input as version ID again, for another take."
  (interactive)
  (let* ((node (diffusion--node (or id diffusion--node-id)))
         (vtag (format "v%s" (alist-get 'version_num node)))
         (input (alist-get 'input_content node)))
    (unless (and (alist-get 'parent_id node) input)
      (user-error "%s wasn't made by a pass, so there is nothing to retake"
                  (diffusion--node-name node)))
    (diffusion--start-job
     `((parent_id . ,(alist-get 'parent_id node))
       (content . ,input)
       (seed_outline . ,(diffusion--plain-text input))
       (comments . ,(vconcat
                     (mapcar (lambda (c)
                               (let ((c (copy-alist c)))
                                 (setf (alist-get 'resolved c) :json-false)
                                 (assq-delete-all 'resolved_in c)))
                             (seq-filter (lambda (c)
                                           (and (equal (alist-get 'resolved_in c) vtag)
                                                (not (equal (alist-get 'source c) "inline"))))
                                         (alist-get 'comments node)))))))))

(defun diffusion-comment (beg end text)
  "Comment TEXT on the region BEG..END; the next pass acts on it."
  (interactive
   (if (use-region-p)
       (list (region-beginning) (region-end) (read-string "Comment: "))
     (list nil nil (read-string "Comment on the whole page: "))))
  (when (string-empty-p (string-trim text)) (user-error "Empty comment"))
  (with-current-buffer (diffusion--page)
    (diffusion--post "/api/comment/add"
                     (list (cons 'node_id diffusion--node-id)
                           (cons 'quote (if beg
                                            (diffusion--plain-text
                                             (buffer-substring-no-properties beg end))
                                          ""))
                           (cons 'comment text))))
  (deactivate-mark)
  (message "Comment added; it steers the next ✦"))

;;;; Comments list

(defvar diffusion-comments-mode-map
  (let ((map (make-sparse-keymap)))
    (define-key map (kbd "d") #'diffusion-comments-delete)
    (define-key map (kbd "g") #'diffusion-comments)
    map))

(define-derived-mode diffusion-comments-mode tabulated-list-mode "Diffusion-Comments"
  "Comments on a Diffusion Interface version.  d deletes one."
  (setq tabulated-list-format [("Status" 9 t) ("On" 30 nil) ("Comment" 0 nil)])
  (tabulated-list-init-header))

(defun diffusion-comments ()
  "List the comments on the version shown in the page."
  (interactive)
  (let* ((id (buffer-local-value 'diffusion--node-id (diffusion--page)))
         (node (diffusion--node id))
         (buf (get-buffer-create "*diffusion-comments*")))
    (with-current-buffer buf
      (diffusion-comments-mode)
      (setq-local diffusion--node-id id)
      (setq tabulated-list-entries
            (mapcar (lambda (c)
                      (list (alist-get 'id c)
                            (vector (if (alist-get 'resolved c)
                                        (format "done %s" (or (alist-get 'resolved_in c) ""))
                                      "open")
                                    (truncate-string-to-width (or (alist-get 'quote c) "") 28 nil nil "…")
                                    (or (alist-get 'comment c) ""))))
                    (alist-get 'comments node)))
      (tabulated-list-print t))
    (display-buffer buf)))

(defun diffusion-comments-delete ()
  "Delete the comment at point."
  (interactive)
  (when-let ((cid (tabulated-list-get-id)))
    (diffusion--post "/api/comment/delete" `((node_id . ,diffusion--node-id) (comment_id . ,cid)))
    (diffusion-comments)))

;;;; Diff and preview

(defun diffusion--text-buffer (name html)
  (with-current-buffer (get-buffer-create name)
    (let ((inhibit-read-only t))
      (erase-buffer)
      (insert (if (eq diffusion-format 'html)
                  (diffusion--plain-text html)
                (diffusion--from-html html))))
    (current-buffer)))

(defun diffusion-diff (&optional id)
  "Show how version ID (default: the shown one) differs from its parent."
  (interactive)
  (let* ((node (diffusion--node (or id (buffer-local-value 'diffusion--node-id (diffusion--page)))))
         (parent (diffusion--node (alist-get 'parent_id node))))
    (unless parent (user-error "v0 has nothing to compare with"))
    (diff-buffers (diffusion--text-buffer
                   (format " *diffusion %s*" (diffusion--node-name parent))
                   (diffusion--display-text parent))
                  (diffusion--text-buffer
                   (format " *diffusion %s*" (diffusion--node-name node))
                   (diffusion--display-text node)))))

(defun diffusion-preview ()
  "Render the page as HTML in a side window."
  (interactive)
  (let ((html (with-current-buffer (diffusion--page)
                (diffusion--to-html (buffer-substring-no-properties (point-min) (point-max)))))
        (buf (get-buffer-create "*diffusion-preview*")))
    (with-current-buffer buf
      (let ((inhibit-read-only t))
        (erase-buffer)
        (insert html)
        (shr-render-region (point-min) (point-max)))
      (goto-char (point-min))
      (special-mode))
    (display-buffer buf)))

;;;; Documents

(defun diffusion-open-document ()
  "Switch the server to another document."
  (interactive)
  (diffusion--save-edits)
  (let* ((docs (alist-get 'documents diffusion--state))
         (choices (mapcar (lambda (d)
                            (cons (format "%s  (v%s, %s versions)"
                                          (alist-get 'title d)
                                          (alist-get 'active_version_num d)
                                          (alist-get 'version_count d))
                                  (alist-get 'doc_id d)))
                          docs))
         (pick (completing-read "Document: " choices nil t)))
    (diffusion--post "/api/doc/load" `((doc_id . ,(cdr (assoc pick choices)))))))

(defun diffusion-new-document ()
  "Start a new, blank document."
  (interactive)
  (diffusion--save-edits)
  (diffusion--post "/api/doc/new" nil)
  (with-current-buffer (diffusion--page) (diffusion--refresh-page t))
  (message "New document: write rough notes, then C-c C-c"))

;;;; Version tree

(defvar diffusion-tree-mode-map
  (let ((map (make-sparse-keymap)))
    (define-key map (kbd "RET") #'diffusion-tree-select)
    (define-key map (kbd "=") #'diffusion-tree-diff)
    (define-key map (kbd "r") #'diffusion-tree-reroll)
    (define-key map (kbd "g") #'diffusion-tree-refresh)
    (define-key map (kbd "n") #'next-line)
    (define-key map (kbd "p") #'previous-line)
    map))

(define-derived-mode diffusion-tree-mode special-mode "Diffusion-Tree"
  "The branching version tree.

\\{diffusion-tree-mode-map}"
  (setq truncate-lines t))

(defun diffusion-tree ()
  "Show the version tree."
  (interactive)
  (let ((buf (get-buffer-create diffusion--tree-buffer)))
    (with-current-buffer buf
      (unless (derived-mode-p 'diffusion-tree-mode) (diffusion-tree-mode))
      (diffusion-tree-refresh))
    (pop-to-buffer buf)))

(defun diffusion-tree-refresh ()
  "Redraw the version tree."
  (interactive)
  (let* ((nodes (mapcar #'cdr (diffusion--nodes)))
         (children (make-hash-table :test #'equal))
         (active (diffusion--active-id))
         (line (line-number-at-pos))
         (inhibit-read-only t))
    (dolist (n nodes)
      (when-let ((p (alist-get 'parent_id n)))
        (push n (gethash p children))))
    (erase-buffer)
    (insert (propertize (format "%s\n\n" (or (alist-get 'project_title diffusion--state) "Versions"))
                        'face 'bold))
    (cl-labels
        ((draw (node prefix last root)
           (let* ((id (alist-get 'id node))
                  (kids (sort (copy-sequence (gethash id children))
                              (lambda (a b) (< (alist-get 'version_num a) (alist-get 'version_num b)))))
                  (start (point)))
             (insert prefix (cond (root "") (last "└─ ") (t "├─ "))
                     (if (equal id active) "● " "○ ")
                     (propertize (diffusion--node-name node)
                                 'face (if (equal id active) 'bold 'default))
                     (if (alist-get 'draft node) (propertize "  (edited)" 'face 'warning) "")
                     (let ((s (alist-get 'diff_summary node)))
                       (if (and s (alist-get 'parent_id node))
                           (propertize (concat "  — " s) 'face 'shadow)
                         ""))
                     "\n")
             (put-text-property start (point) 'diffusion-node id)
             (let ((child-prefix (concat prefix (cond (root "") (last "   ") (t "│  ")))))
               (while kids
                 (draw (car kids) child-prefix (null (cdr kids)) nil)
                 (setq kids (cdr kids)))))))
      (when-let ((root (diffusion--node (diffusion--root-id))))
        (draw root "" t t)))
    (insert (propertize "\nRET open · = diff with parent · r another take · g refresh\n"
                        'face 'shadow))
    (goto-char (point-min))
    (forward-line (1- line))))

(defun diffusion--tree-node-at-point ()
  (or (get-text-property (point) 'diffusion-node)
      (user-error "No version on this line")))

(defun diffusion-tree-select ()
  "Open the version on this line."
  (interactive)
  (diffusion-select (diffusion--tree-node-at-point)))

(defun diffusion-tree-diff ()
  "Diff the version on this line against its parent."
  (interactive)
  (diffusion-diff (diffusion--tree-node-at-point)))

(defun diffusion-tree-reroll ()
  "↻ Another take on the version on this line."
  (interactive)
  (diffusion-reroll (diffusion--tree-node-at-point)))

(provide 'diffusion)
;;; diffusion.el ---  ends here
