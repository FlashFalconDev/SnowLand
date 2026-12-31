"""Private evidence and invalidation shared by individual and whole-class changes."""
import json
from datetime import date
from django.core.serializers.json import DjangoJSONEncoder
from django.utils import timezone
from Client.tenant_settings import insurance_ledger_settings

from .insurance_cutoff import INSURANCE_COURSE_CHANGE_REVIEW
from .insurance_ledger import guard_paused_premium
from .insurance_eligibility import insured_minor_course_change, member_insurance_eligibility
from .models import MemberCourseDocumentRevision


INSURANCE_RECHECK_STATUSES = ('insured', 'ineligible')


def capture_course_documents(members, previous_courses, new_courses):
    entries=[]
    for member in members:
        signed=bool(member.waiver_signature or member.waiver_completed_at)
        recheck_insurance = member.insurance_processing_status in INSURANCE_RECHECK_STATUSES
        if not (signed or recheck_insurance):
            continue
        snapshot={key:getattr(member,key) for key in [
            'insurance_data','insurance_processing_status','insurance_premium_amount','insurance_premium_currency',
            'insurance_processing_updated_at','insurance_processing_updated_by_id','insurance_completed_at','insurance_premium_ledger_key',
            'waiver_signature','waiver_document_version','waiver_document_snapshot','waiver_completed_at','media_consent',
            'user_id','guardian_id','waiver_resign_required']}
        snapshot.update(previous_courses=previous_courses,new_courses=new_courses)
        entries.append((member,json.loads(json.dumps(snapshot,cls=DjangoJSONEncoder)),signed,recheck_insurance))
    return entries


def save_course_documents(entries, revision, actor):
    for member,snapshot,signed,recheck_insurance in entries:
        MemberCourseDocumentRevision.objects.create(member=member,revision=revision,snapshot=snapshot)
        fields=[]
        if signed:
            member.waiver_resign_required=True;fields.append('waiver_resign_required')
        if recheck_insurance:
            previous_date = min((date.fromisoformat(course['date']) for course in snapshot['previous_courses']), default=None)
            new_dates = [date.fromisoformat(course['date']) for course in snapshot['new_courses']]
            if insured_minor_course_change(member, previous_date, min(new_dates, default=None)):
                answers = member.pre_course_answers if isinstance(member.pre_course_answers, dict) else {}
                member.pre_course_answers = {**answers, INSURANCE_COURSE_CHANGE_REVIEW: True}
                fields.append('pre_course_answers')
            eligibility, _ = member_insurance_eligibility(member, dates=new_dates)
            # A rules conflict with existing coverage needs reconciliation before
            # changing the live policy status or premium. The private revision stays available.
            if eligibility and eligibility['reason'] == 'needs_manual_review':
                recheck_insurance = False
        if recheck_insurance:
            if member.insurance_premium_ledger_key and member.insurance_premium_amount:
                guard_paused_premium(insurance_ledger_settings(member.reservation.group.client), has_history=True)
            member.insurance_processing_status='checking'
            member.insurance_processing_updated_at=timezone.now()
            member.insurance_processing_updated_by=actor
            member.insurance_premium_amount=None;member.insurance_premium_currency=''
            member.insurance_premium_ledger_key=None
            fields.extend(['insurance_processing_status','insurance_processing_updated_at','insurance_processing_updated_by',
                'insurance_premium_amount','insurance_premium_currency','insurance_premium_ledger_key'])
        if fields:
            member.save(update_fields=fields)
