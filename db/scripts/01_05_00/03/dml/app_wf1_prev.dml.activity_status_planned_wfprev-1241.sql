-- WFPREV-1241
-- Activity status adjustments:
--   * add 'Planned' as the first status (and the default for new activities, set in the client)
--   * re-order to Planned, In Progress, Completed, Cancelled, Deferred
--   * move every 'Substantially Complete' activity to 'In Progress'
--   * retire (not delete) 'Substantially Complete' by expiring it
-- Order matters: activities are moved before the code is expired.

insert into wfprev.activity_status_code (activity_status_code, description, display_order, effective_date, expiry_date, revision_count, create_user, create_date, update_user, update_date)
values ('PLANNED', 'Planned', 1, to_date('01-01-2000', 'dd-mm-yyyy'), to_date('31-12-9999', 'dd-mm-yyyy'), 0, 'WFPREV-1241', current_date, 'WFPREV-1241', current_date)
on conflict (activity_status_code) do nothing;

update wfprev.activity_status_code
   set display_order = case activity_status_code
                         when 'ACTIVE'    then 2
                         when 'COMPLETED' then 3
                         when 'CANCELLED' then 4
                         when 'DEFERRED'  then 5
                       end,
       revision_count = revision_count + 1,
       update_user = 'WFPREV-1241',
       update_date = current_date
 where activity_status_code in ('ACTIVE', 'COMPLETED', 'CANCELLED', 'DEFERRED');

update wfprev.activity
   set activity_status_code = 'ACTIVE',
       revision_count = revision_count + 1,
       update_user = 'WFPREV-1241',
       update_date = current_timestamp
 where activity_status_code = 'SUBS_COMPL';

update wfprev.activity_status_code
   set expiry_date = current_date,
       revision_count = revision_count + 1,
       update_user = 'WFPREV-1241',
       update_date = current_date
 where activity_status_code = 'SUBS_COMPL';
