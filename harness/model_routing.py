"""Versioned routing heuristic; no claim to measure semantic difficulty."""
import re
from context_manager import InvalidUpdate
TIERS=('low','mid','high')

def choose(prompt,models,mode,signals):
    if not isinstance(models,dict) or set(models)!=set(TIERS):raise InvalidUpdate('Configure all three model tiers')
    from strata_model import is_strata
    from engine_profiles import is_engine
    from remote_profiles import is_remote
    for value in models.values():
        if not isinstance(value,str) or not value.strip() or len(value)>200 or ('cloud' in value.lower() and not is_strata(value) and not is_engine(value) and not is_remote(value)) or (value.startswith('strata:') and not is_strata(value)) or (value.startswith('sutra:') and not (is_engine(value) or is_remote(value))):
            raise InvalidUpdate('Each tier needs an installed or registered model name')
    # Resource modes are emitted by the central host workflow after a receipted
    # fallback. They are not offered as user model choices.
    resource_mode=mode in ('resource-low','resource-mid')
    if mode not in ('auto',*TIERS) and not resource_mode:raise InvalidUpdate('Unknown routing mode')
    if not isinstance(prompt,str) or not 1<=len(prompt.strip())<=1800:raise InvalidUpdate('Prompt must be 1..1800 characters')
    for key in ('source_files','selected_files','unresolved_calls'):
        if type(signals.get(key)) is not int or signals[key]<0:raise InvalidUpdate('Invalid routing measurement '+key)
    quality_profile = 'review_intent' in signals
    if quality_profile and signals['review_intent'] != 'architecture':
        raise InvalidUpdate('Unknown routing review intent')
    extraction = 'review_stage' in signals
    if extraction and (not quality_profile or signals['review_stage'] != 'partition_evidence'):
        raise InvalidUpdate('Unknown routing review stage')
    difficult=bool(re.search(r'\b(architecture|security|audit|concurrency|race|refactor|whole|entire)\b',prompt,re.I))
    broad=bool(re.search(r'\b(codebase|repository|dependencies|integration|compare|across)\b',prompt,re.I))
    # With no source evidence Auto always starts small. Workspace work may use
    # the existing breadth heuristic only after the host has paged fresh source.
    evidence=signals['source_files']>0 and signals['selected_files']>0
    tier=('high' if difficult else 'mid' if broad or len(prompt)>500 or signals['selected_files']>3 else 'low') if evidence else 'low'
    reason='explicit user override' if mode!='auto' else 'small-model first' if not evidence else 'fresh-source breadth assessment' if tier!='low' else 'focused request'
    if mode == 'auto' and quality_profile and evidence:
        # The current request's bound report requirements select synthesis
        # capacity. This is not a semantic difficulty measurement or admission.
        tier = 'low' if extraction else 'high'
        reason = ('source evidence extraction for assigned partition' if extraction
                  else 'structured architecture synthesis after fresh source')
    if mode!='auto':tier=mode.removeprefix('resource-') if resource_mode else mode
    if resource_mode:reason='governed resource fallback'
    policy = 'local-tier-routing-v4' if extraction else ('local-tier-routing-v3' if quality_profile else 'local-tier-routing-v2')
    return {'policy':policy,'tier':tier,'model':models[tier],'mode':mode,'models':dict(models),
            'signals':dict(signals),'reason':reason,'semantic_complexity_verified':False,'automatic_escalation':mode=='auto'}
