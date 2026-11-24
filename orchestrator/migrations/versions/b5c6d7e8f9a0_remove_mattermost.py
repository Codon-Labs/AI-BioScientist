"""remove mattermost: the interface is Claude Code, the output sink is an Obsidian vault

Revision ID: b5c6d7e8f9a0
Revises: a4b5c6d7e8f9
Create Date: 2026-11-24 00:00:00.000000

docs/23-claude-code-obsidian.md. Mattermost is gone, so every column that only
existed to talk to it goes too:

  org.mattermost_team_id          -> org.slug (same data, honest name)
  org.grounding_log_channel_id    dropped
  agent.mattermost_bot_user_id    dropped
  agent.encrypted_mattermost_bot_token dropped
  experiment.channel_id           dropped, together with the "one active
                                  experiment per channel" unique index (an
                                  experiment is now addressed by its own id;
                                  several can be active at once);
                                  experiment.slug and experiment.question added
  task.mattermost_thread_id       -> task.client_ref (nullable, caller-supplied)
  response.mattermost_message_id  dropped, response.vault_note added
  attachment.source_type          'mattermost_file' rows become 'file'

The downgrade restores the old shape (channel_id is back-filled with each
row's own id so the per-channel unique index can be rebuilt).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'b5c6d7e8f9a0'
down_revision: Union[str, Sequence[str], None] = 'a4b5c6d7e8f9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # org
    op.alter_column('org', 'mattermost_team_id', new_column_name='slug')
    op.drop_column('org', 'grounding_log_channel_id')

    # agent
    op.drop_column('agent', 'encrypted_mattermost_bot_token')
    op.drop_column('agent', 'mattermost_bot_user_id')

    # experiment
    op.drop_index('ix_experiment_one_active_per_channel', table_name='experiment')
    op.drop_column('experiment', 'channel_id')
    op.add_column('experiment', sa.Column('slug', sa.String(), nullable=True))
    op.add_column('experiment', sa.Column('question', sa.Text(), nullable=True))

    # task
    op.alter_column('task', 'mattermost_thread_id', new_column_name='client_ref', nullable=True)

    # response
    op.drop_column('response', 'mattermost_message_id')
    op.add_column('response', sa.Column('vault_note', sa.String(), nullable=True))

    # attachment
    op.execute("UPDATE attachment SET source_type = 'file' WHERE source_type = 'mattermost_file'")


def downgrade() -> None:
    op.execute("UPDATE attachment SET source_type = 'mattermost_file' WHERE source_type = 'file'")

    op.drop_column('response', 'vault_note')
    op.add_column('response', sa.Column('mattermost_message_id', sa.String(), nullable=True))

    op.execute("UPDATE task SET client_ref = id::text WHERE client_ref IS NULL")
    op.alter_column('task', 'client_ref', new_column_name='mattermost_thread_id', nullable=False)

    op.drop_column('experiment', 'question')
    op.drop_column('experiment', 'slug')
    op.add_column('experiment', sa.Column('channel_id', sa.String(), nullable=True))
    op.execute("UPDATE experiment SET channel_id = id::text")
    op.alter_column('experiment', 'channel_id', nullable=False)
    op.create_index(
        'ix_experiment_one_active_per_channel', 'experiment', ['channel_id'],
        unique=True, postgresql_where=sa.text("status = 'active'"),
    )

    op.add_column('agent', sa.Column('mattermost_bot_user_id', sa.String(), nullable=True))
    op.execute("UPDATE agent SET mattermost_bot_user_id = ''")
    op.alter_column('agent', 'mattermost_bot_user_id', nullable=False)
    op.add_column('agent', sa.Column('encrypted_mattermost_bot_token', sa.Text(), nullable=True))

    op.add_column('org', sa.Column('grounding_log_channel_id', sa.String(), nullable=True))
    op.alter_column('org', 'slug', new_column_name='mattermost_team_id')
