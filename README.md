# Smart Learning and Assessment System (Flask + Supabase)
Stack: Flask, Supabase (Auth, PostgreSQL, Storage), Anthropic API, ReportLab, Bootstrap.

## Setup
1. Supabase dashboard > SQL Editor: paste `supabase/migrations/001_initial_schema.sql` and Run. It creates tables, RLS policies and the private `generated-pdfs` bucket. If a table named users, topics, questions or attempts already exists in `public`, check it first: it will not be altered.
2. Authentication > URL Configuration: add `http://127.0.0.1:5000/reset` to Redirect URLs. Email confirmation follows your project's Email provider setting.
3. On Windows (PowerShell, Python 3.10+):

        python -m venv .venv
        .venv\Scripts\activate
        pip install -r requirements.txt
        copy .env.example .env
        notepad .env
        python -m pytest
        python app.py

4. Open http://127.0.0.1:5000 and register. Everyone starts as a student. To make a faculty account, run in the SQL Editor:

        update public.users set role='faculty' where id=(select id from auth.users where email='teacher@example.com');

`test_supabase_connection.py` checks connectivity once `.env` is filled in.
`tests/rls.sql` (with `stub.sql`) is for a throwaway local PostgreSQL only. Never run it on Supabase.

## Common errors
- "relation/function not found": run the migration.
- "Invalid API key": check `.env`.
- "Object not found" on PDF: faculty must save the notes first.
- "Email not confirmed": use the link in the email.
