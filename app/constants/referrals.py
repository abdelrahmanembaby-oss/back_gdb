from typing import TypedDict, List

class ReferralMilestone(TypedDict):
    count: int
    label: str
    reward_type: str
    credit_amount: float

# The current business logic for rewards
# Tiers: 1 (1 wk Pro), 3 ($50), 5 (1 mo Pro), 10 (Badge), 10+ ($10 each)
REFERRAL_MILESTONES: List[ReferralMilestone] = [
    {
        "count": 1, 
        "label": "1 qualified referral (after 48h) for 1 week Pro access", 
        "reward_type": "1 week Pro", 
        "credit_amount": 0.0
    },
    {
        "count": 3, 
        "label": "3 qualified referrals (after 48h) for $50 compute credits", 
        "reward_type": "$50 Credits", 
        "credit_amount": 50.0
    },
    {
        "count": 5, 
        "label": "5 qualified referrals (after 48h) for 1 month Pro access", 
        "reward_type": "1 month Pro", 
        "credit_amount": 0.0
    },
    {
        "count": 10, 
        "label": "10 qualified referrals (after 48h) for Early Access Badge", 
        "reward_type": "Early feature access badge", 
        "credit_amount": 0.0
    },
]

# Fallback rewards for users who exceed all defined milestones
RECURRING_REWARD_CREDITS = 10.0
RECURRING_REWARD_TYPE = "$10 Credits"

# Minimum hours a referral must exist before being eligible for qualification
REFERRAL_QUALIFICATION_HOURS = 48

# Credits expire after 30 days
CREDIT_EXPIRY_DAYS = 30
