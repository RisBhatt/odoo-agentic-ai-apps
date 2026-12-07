# -*- coding: utf-8 -*-
from odoo import api, fields, models, _


class MrpIntelligenceAlert(models.Model):
    _name = 'mrp.intelligence.alert'
    _description = 'MRP Intelligence Operational Alert'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'severity desc, due_date asc, id desc'
    _check_company_auto = True

    name = fields.Char(
        string='Reference', required=True, copy=False, readonly=True,
        default=lambda self: _('New'),
    )
    analysis_id = fields.Many2one(
        'mrp.intelligence.analysis', string='Analysis',
        ondelete='cascade', check_company=True, index=True,
    )
    company_id = fields.Many2one(
        'res.company', string='Company', required=True,
        default=lambda self: self.env.company, index=True,
    )
    category = fields.Selection([
        ('shortage', 'Component Shortage'),
        ('overdue_mo', 'Overdue MO'),
        ('capacity_overload', 'Work Center Overload'),
        ('late_supply', 'Late Component Supply'),
        ('missing_data', 'Missing Master Data'),
    ], string='Category', required=True, default='shortage', index=True)
    severity = fields.Selection([
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
        ('critical', 'Critical'),
    ], string='Severity', required=True, default='medium', tracking=True, index=True)
    title = fields.Char(string='Alert Title', required=True)
    description = fields.Text(string='Evidence & Details')
    res_model = fields.Char(string='Affected Model')
    res_id = fields.Integer(string='Affected Record ID')
    due_date = fields.Date(string='Due Date')
    assigned_to = fields.Many2one(
        'res.users', string='Assigned To',
        default=lambda self: self.env.user, tracking=True,
    )
    state = fields.Selection([
        ('open', 'Open'),
        ('in_progress', 'In Progress'),
        ('resolved', 'Resolved'),
        ('dismissed', 'Dismissed'),
    ], string='Status', required=True, default='open', tracking=True, index=True)
    resolution_note = fields.Text(string='Resolution Note')
    actual_delay_hours = fields.Float(string='Actual Delay (Hours)', digits=(10, 2))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', _('New')) == _('New'):
                vals['name'] = self.env['ir.sequence'].next_by_code('mrp.intelligence.alert') or _('New')
        return super().create(vals_list)

    def action_start(self):
        self.write({'state': 'in_progress'})

    def action_resolve(self):
        self.write({'state': 'resolved'})

    def action_dismiss(self):
        self.write({'state': 'dismissed'})

    def action_open_affected_record(self):
        self.ensure_one()
        if not self.res_model or not self.res_id:
            return False
        return {
            'type': 'ir.actions.act_window',
            'res_model': self.res_model,
            'res_id': self.res_id,
            'view_mode': 'form',
            'target': 'current',
        }

    def action_schedule_activity(self):
        """Create a standard Odoo mail.activity for the assigned planner."""
        for alert in self:
            alert.activity_schedule(
                'mail.mail_activity_data_todo',
                summary=alert.title,
                note=alert.description or alert.title,
                user_id=(alert.assigned_to or self.env.user).id,
                date_deadline=alert.due_date or fields.Date.context_today(alert),
            )
        return True
